import os
import re
import random
import logging
import json
import copy
import shutil
import tempfile
from datetime import datetime, timedelta
import time
import threading
import asyncio
from flask import Flask, request, jsonify
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, ReplyKeyboardMarkup
)
from telegram.ext import (
    ApplicationBuilder, CommandHandler, CallbackQueryHandler, ContextTypes,
    MessageHandler, filters
)

# Import from bot modules
from bot.config import OWNER_USER_ID, ADMIN_USER_IDS, GEOGRAPHIC_ZONES, REGIONS, DISTANCE_TIERS
from bot.utils import (
    escape_markdown, apply_strikethrough, clean_emoji_from_name,
    normalize_category, get_category_emoji, get_category, get_product_type,
    get_quantity_display_text, parse_qty_display,
    point_in_polygon, detect_region_from_coordinates, get_address_coordinates
)

# Import location tracking module
import bot.location
from bot.location import (
    ensure_address_has_coordinates, strip_coordinates_from_address,
    calculate_driving_time, get_minimum_for_drive_time,
    send_location_based_notification, update_serving_region,
    run_webhook_server, REGION_BUTTONS
)

# Import database module
from bot import database as db
from bot.database import (
    init_connection_pool, create_database_indexes, init_database_tables, 
    init_admins_table, get_all_admins, add_admin, remove_admin, get_admin_details, 
    get_user_addresses, get_category_products,
    enroll_in_competition, is_enrolled_in_competition, increment_competition_invite,
    get_competition_leaderboard, get_user_competition_rank, get_competition_aggregate_stats,
    is_spin_rigging_enabled, set_spin_rigging_enabled
)

# Set up logging
logging.basicConfig(level=logging.INFO)

# Suppress verbose HTTP polling logs to keep console clean
logging.getLogger('httpx').setLevel(logging.WARNING)  # Only show HTTP warnings/errors
logging.getLogger('telegram.ext.Application').setLevel(logging.WARNING)  # Reduce telegram lib noise


# Note: ADMIN_USER_IDS, GEOGRAPHIC_ZONES, REGIONS now imported from bot.config
# Location tracking functionality now in bot.location module

# =================== Product Management ===================
# Products managed directly through database
# In-memory product storage (loaded from database)
fallback_products = {}
# Track users who have unlocked hidden menu
hidden_unlocked = set()

# =================== Verification System ===================
# Track verified users
verified_users = set()

# =================== User Blocking System ===================
# Track blocked users - these users are banned and cannot access the bot
blocked_users = set()

# TESTING MODE: Clear all verified users for referral testing
def clear_all_verified_users():
    """Clear all verified users for testing purposes"""
    global verified_users
    verified_users.clear()
    print("🧪 TESTING: Cleared all verified users for referral testing")

# =================== Referral System ===================
# Track user referral codes and who referred whom
user_referral_codes = {}  # user_id -> their unique referral code
referral_tracking = {}    # referrer_user_id -> [list of referred user_ids]

# =================== User Verification Tracking ===================
# Enhanced tracking for admin member management
user_verification_data = {}  # user_id -> {referred_by_code, referred_by_user, join_date, verification_method}

# =================== Referral Reward System ===================
# Track referral rewards for users
user_referral_rewards = {}  # user_id -> {pending_rewards: [], claimed_rewards: [], total_referred: 0}

# =================== Anti-Spam / Debounce Protection ===================
# Prevent duplicate button clicks (spam protection)
last_button_click = {}  # (user_id, callback_data) -> timestamp
DEBOUNCE_SECONDS = 0.5  # Ignore duplicate clicks within this window

def initialize_user_rewards(user_id):
    """Initialize reward structure for a user if it doesn't exist"""
    if user_id not in user_referral_rewards:
        user_referral_rewards[user_id] = {
            'pending_rewards': [],
            'claimed_rewards': [],
            'total_referred': 0
        }

def calculate_referral_reward(referrer_id):
    """Calculate what reward type should be given based on total referrals"""
    initialize_user_rewards(referrer_id)
    
    total_referred = user_referral_rewards[referrer_id]['total_referred']
    reward_type = None
    reward_message = None
    
    # Every confirmed order from a referred user = free_8th
    reward_type = "free_8th"
    reward_message = "A person you invited made their 1st purchase, you now qualify for a free 8th on the side of your next order"
    
    # Check if this is also a milestone reward (every 3rd person: 3rd, 6th, 9th, etc.)
    if (total_referred + 1) % 3 == 0:
        reward_type = "free_7th"  # Upgrade to better reward
        ordinal = ["", "", "", "3rd", "", "", "6th", "", "", "9th", "", "", "12th"][min(total_referred + 1, 12)]
        reward_message = f"Congratulations! You just referred your {ordinal} person. You now qualify for a free 7th on the side of your next order!"
    
    return reward_type, reward_message

async def notify_inviter_of_reward(referrer_id, referred_user_id, context):
    """Send notification to inviter about earning a reward"""
    try:
        reward_type, reward_message = calculate_referral_reward(referrer_id)
        
        # Create reward entry
        reward_entry = {
            'type': reward_type,
            'earned_date': datetime.now().isoformat(),
            'earned_from_user': referred_user_id,
            'status': 'pending',
            'description': reward_message
        }
        
        # Add reward to user's pending rewards
        initialize_user_rewards(referrer_id)
        user_referral_rewards[referrer_id]['pending_rewards'].append(reward_entry)
        user_referral_rewards[referrer_id]['total_referred'] += 1
        
        # Save the updated data
        save_bot_data()
        
        # Send notification popup to inviter
        reward_icon = "🎁" if reward_type == "free_8th" else "🎉"
        await context.bot.send_message(
            chat_id=referrer_id,
            text=f"{reward_icon} **REWARD EARNED!**\n\n{reward_message}\n\n🎁 Check your Invite Friends menu to claim your reward!",
            parse_mode="Markdown"
        )
        
        print(f"🎉 Sent {reward_type} reward notification to user {referrer_id} for referring user {referred_user_id}")
        return True
        
    except Exception as e:
        print(f"❌ Failed to notify inviter {referrer_id} of reward: {e}")
        return False

def is_user_verified(user_id):
    """Check if a user is verified"""
    return user_id in verified_users

async def get_verified_user_count():
    """Get count of all verified users from database"""
    try:
        conn = await get_db_connection()
        cursor = await conn.cursor()
        await cursor.execute("SELECT COUNT(*) FROM users WHERE is_verified = TRUE")
        count_result = await cursor.fetchone()
        await cursor.close()
        await conn.close()
        return count_result[0] if count_result else 0
    except Exception as e:
        print(f"❌ Error getting verified user count: {e}")
        # Fallback to in-memory count
        return len(verified_users)

async def get_all_verified_user_ids():
    """Get list of all verified user IDs from database"""
    try:
        conn = await get_db_connection()
        cursor = await conn.cursor()
        await cursor.execute("SELECT user_id FROM users WHERE is_verified = TRUE")
        rows = await cursor.fetchall()
        await cursor.close()
        await conn.close()
        return [row[0] for row in rows]
    except Exception as e:
        print(f"❌ Error getting verified user IDs: {e}")
        # Fallback to in-memory set
        return list(verified_users)

def validate_referral_code(code):
    """Validate referral code - returns True if valid"""
    code = code.strip()
    
    # Check admin codes only for actual admins in development (removed backdoor for production security)
    import os
    if os.getenv('ALLOW_ADMIN_TEST_CODES') == 'true':
        admin_codes = ["admin01"]  # Only enabled with environment flag
        if code.lower() in [c.lower() for c in admin_codes]:
            return True
    
    # Check user-generated referral codes
    for user_id, user_code in user_referral_codes.items():
        if code == user_code:
            return True
    
    return False

def generate_referral_code(user_id):
    """Generate unique 7-digit referral code for a user - checks database for persistence"""
    # Check in-memory first (fast path)
    if user_id in user_referral_codes:
        return user_referral_codes[user_id]
    
    # Check database to ensure we don't regenerate existing codes
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT referral_code FROM users WHERE user_id = %s AND referral_code IS NOT NULL", (user_id,))
        result = cursor.fetchone()
        cursor.close()
        conn.close()
        
        if result and result[0]:
            # Found existing code in database, use it
            existing_code = result[0]
            user_referral_codes[user_id] = existing_code
            print(f"✅ Loaded existing referral code for user {user_id}: {existing_code}")
            return existing_code
    except Exception as e:
        print(f"⚠️ Error checking database for referral code: {e}")
    
    # No existing code found - generate new one
    # Generate simple 7-digit code (numbers and uppercase letters, easy to type)
    # Avoid confusing characters like 0, O, I, 1
    allowed_chars = '23456789ABCDEFGHJKLMNPQRSTUVWXYZ'
    
    # Generate random 7-digit code
    referral_code = ''.join(random.choices(allowed_chars, k=7))
    
    # Ensure uniqueness - check against all existing codes
    all_existing_codes = set(user_referral_codes.values())
    admin_codes = {"admin01"}  # Add admin codes to avoid conflicts
    all_existing_codes.update(admin_codes)
    
    while referral_code in all_existing_codes:
        referral_code = ''.join(random.choices(allowed_chars, k=7))
    
    user_referral_codes[user_id] = referral_code
    
    # Initialize referral tracking for this user
    if user_id not in referral_tracking:
        referral_tracking[user_id] = []
    
    save_bot_data()
    print(f"🎯 Generated new 7-digit referral code for user {user_id}: {referral_code}")
    return referral_code

def get_referrer_from_code(code):
    """Get the user ID who owns this referral code"""
    for user_id, user_code in user_referral_codes.items():
        if code == user_code:
            return user_id
    return None

def show_verification_screen():
    """Create verification screen with buttons - simplified with only referral code entry"""
    buttons = [
        [InlineKeyboardButton("🔑 Enter Referral Code", callback_data="enter_referral_code")]
    ]
    
    # Use custom verification message if set, otherwise use default
    if verification_screen_message:
        message_text = verification_screen_message
    else:
        # Default fallback text
        message_text = (
            "🔒 **Account Verification Required**\n\n"
            "Welcome! To access the TTK Menu Bot, you need to verify your account first.\n\n"
            "🔑 **Enter your referral code below to get started.**\n\n"
            "❗ *Access to all bot features is restricted until verification is complete.*"
        )
    
    return message_text, InlineKeyboardMarkup(buttons)

def check_verified_or_redirect(user_id, user_first_name=None, referral_code=None, user_last_name=None, username=None):
    """Centralized function to check verification status and blocking
    
    Args:
        user_id: Telegram user ID
        user_first_name: User's first name
        referral_code: Optional referral code if user arrived via invite link
        user_last_name: User's last name
        username: User's username
    
    Returns:
        tuple: (is_verified: bool, verification_screen_data: tuple or None, newly_verified: bool)
        If blocked or not verified, returns (False, (message_text, keyboard), False)
        If verified and not blocked, returns (True, None, newly_verified)
        newly_verified is True if user was just auto-verified through open gate
    """
    # First check if user is blocked - blocked users cannot access anything
    if user_id in blocked_users:
        return False, (
            "❌ **Account Blocked**\n\n"
            "Your account has been blocked by administrators.\n\n"
            "You cannot access this bot at this time.\n\n"
            "Contact support if you believe this is an error.",
            InlineKeyboardMarkup([])
        ), False
    
    # Check if user is already verified
    if is_user_verified(user_id):
        return True, None, False
    
    # NEW: Check if shop gate is unlocked - auto-verify new users
    if shop_unlocked:
        # Auto-verify user through open gate
        verified_users.add(user_id)
        
        # Grant welcome spin to new user
        grant_welcome_spin(user_id)
        
        # If user came via referral link, track the real referrer
        referrer_id = None
        verification_method = "open_gate"
        used_code = 'OPEN_GATE'
        
        if referral_code and validate_referral_code(referral_code):
            # Valid referral code - track the actual referrer
            referrer_id = get_referrer_from_code(referral_code)
            verification_method = "admin" if referral_code.lower() in ["admin01"] else "referral"
            used_code = referral_code
            
            # Track referral for rewards and competition
            if referrer_id and referrer_id != user_id:
                if referrer_id not in referral_tracking:
                    referral_tracking[referrer_id] = []
                referral_tracking[referrer_id].append(user_id)
                print(f"📈 User {referrer_id} referred user {user_id} via open gate with code {referral_code}")
                
                # Increment competition invite count if referrer is enrolled
                increment_competition_invite(referrer_id)
        
        # Track join method with actual referrer info
        user_verification_data[user_id] = {
            'referred_by_code': used_code,
            'referred_by_user': referrer_id if referrer_id and referrer_id != user_id else None,
            'join_date': datetime.now().strftime('%Y-%m-%d'),
            'verification_method': verification_method,
            'first_name': user_first_name or 'Unknown',
            'last_name': user_last_name or '',
            'username': username or '',
            'admin_notification_pending': True
        }
        
        # Store referrer name for admin notifications
        if referrer_id and referrer_id in user_verification_data:
            ref_data = user_verification_data[referrer_id]
            ref_first = ref_data.get('first_name', '')
            ref_last = ref_data.get('last_name', '')
            ref_username = ref_data.get('username', '')
            if ref_first or ref_last:
                referrer_name = f"{ref_first} {ref_last}".strip()
            elif ref_username:
                referrer_name = f"@{ref_username}"
            else:
                referrer_name = f"User ID {referrer_id}"
        else:
            referrer_name = "Direct Admin Verification" if used_code == 'OPEN_GATE' else f"User ID {referrer_id}"
        
        user_verification_data[user_id]['referrer_name'] = referrer_name
        
        # Save the verification data
        save_bot_data()
        
        # Send admin notification about new open gate user (need context for async call)
        print(f"🔓 Auto-verified user {user_id} via open gate - shop unlocked (referrer: {referrer_id or 'None'})")
        return True, None, True
    
    # Shop is locked - show verification screen
    return False, show_verification_screen(), False

# Store users waiting for referral code input
awaiting_referral_input = set()

# =================== Verification Handlers ===================
async def handle_verification_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle Enter Referral Code button"""
    query = update.callback_query
    await query.answer()
    
    user_id = query.from_user.id
    awaiting_referral_input.add(user_id)
    
    buttons = [[InlineKeyboardButton("❌ Cancel", callback_data="verification_cancel")]]
    
    await query.edit_message_text(
        "🔑 **Enter Referral Code**\n\n"
        "Please type your referral code below:\n\n"
        "💬 Type your referral code in the chat and press Enter.\n\n"
        "❗ *Make sure you type it correctly.*",
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="Markdown"
    )

async def handle_dm_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle DM Admin button"""
    query = update.callback_query
    await query.answer()
    
    buttons = [[InlineKeyboardButton("🔙 Back to Verification", callback_data="verification_back")]]
    
    await query.edit_message_text(
        "💬 **Contact Admin for Verification**\n\n"
        "To get verified, please contact the admin:\n\n"
        "📱 **Admin Contact:**\n"
        "• Send a direct message to the bot admin\n"
        "• Or ask for a referral code from existing users\n\n"
        "🕐 **Response Time:**\n"
        "• Usually within a few hours during business hours\n"
        "• Please be patient for a response\n\n"
        "❗ *You need admin approval to access the bot.*",
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="Markdown"
    )

async def handle_verification_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle verification cancel"""
    query = update.callback_query
    await query.answer()
    
    user_id = query.from_user.id
    awaiting_referral_input.discard(user_id)
    
    # Show verification screen again
    message_text, keyboard = show_verification_screen()
    await query.edit_message_text(
        message_text,
        reply_markup=keyboard,
        parse_mode="Markdown"
    )

async def handle_verification_back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle back to verification from admin contact"""
    query = update.callback_query
    await query.answer()
    
    # Show verification screen again
    message_text, keyboard = show_verification_screen()
    await query.edit_message_text(
        message_text,
        reply_markup=keyboard,
        parse_mode="Markdown"
    )

async def handle_referral_code_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle text input for referral codes"""
    user_id = update.message.from_user.id
    
    # Check if user is waiting for referral code input
    if user_id not in awaiting_referral_input:
        return  # Ignore if not waiting for input
    
    code = update.message.text.strip()
    
    if validate_referral_code(code):
        # Check if user is blocked - blocked users cannot be verified
        if user_id in blocked_users:
            await update.message.reply_text(
                "❌ **Account Blocked**\n\n"
                "Your account has been blocked by administrators.\n\n"
                "You cannot access this bot at this time.\n\n"
                "Contact support if you believe this is an error.",
                parse_mode="Markdown"
            )
            awaiting_referral_input.discard(user_id)
            return
        
        # Valid code - verify user
        verified_users.add(user_id)
        awaiting_referral_input.discard(user_id)
        
        # Grant welcome spin to new user
        grant_welcome_spin(user_id)
        
        # Track referral if it's a user-generated code (not admin code)
        referrer_id = get_referrer_from_code(code)
        verification_method = "admin" if code.lower() in ["admin01"] else "referral"
        
        # Store detailed verification data for admin member management
        user_verification_data[user_id] = {
            'referred_by_code': code,
            'referred_by_user': referrer_id if referrer_id and referrer_id != user_id else None,
            'join_date': datetime.now().strftime('%Y-%m-%d'),
            'verification_method': verification_method,
            'first_name': update.message.from_user.first_name or 'Unknown',
            'last_name': update.message.from_user.last_name or '',
            'username': update.message.from_user.username or '',
            'admin_notification_pending': True
        }
        
        if referrer_id and referrer_id != user_id:  # Make sure user didn't use their own code
            if referrer_id not in referral_tracking:
                referral_tracking[referrer_id] = []
            referral_tracking[referrer_id].append(user_id)
            print(f"📈 User {referrer_id} referred user {user_id} with code {code}")
            
            # Increment competition invite count if referrer is enrolled
            increment_competition_invite(referrer_id)
        
        # Store referrer name for later admin notification (when user selects region)
        referrer_name = "Direct Admin Verification"
        if referrer_id and referrer_id in user_verification_data:
            ref_data = user_verification_data[referrer_id]
            ref_first = ref_data.get('first_name', '')
            ref_last = ref_data.get('last_name', '')
            ref_username = ref_data.get('username', '')
            
            referrer_name = f"{ref_first} {ref_last}".strip()
            if ref_username:
                referrer_name += f" (@{ref_username})"
            if not referrer_name.strip():
                referrer_name = f"User ID {referrer_id}"
        elif verification_method == "admin":
            referrer_name = "Direct Admin Verification"
        elif referrer_id:
            referrer_name = f"User ID {referrer_id}"
        
        user_verification_data[user_id]['referrer_name'] = referrer_name
        
        # Save data
        save_bot_data()
        
        await update.message.reply_text(
            "✅ **Verification Successful!**\n\n"
            "🎉 Welcome to TTK Menu Bot!\n\n"
            "Your account has been verified and you now have full access to all bot features.\n\n"
            "🚀 Use /menu to access the main menu and start exploring!",
            parse_mode="Markdown"
        )
        
        # Show main menu automatically
        await show_main_menu(update, context)
    else:
        # Invalid code
        await update.message.reply_text(
            "❌ **Invalid Referral Code**\n\n"
            "The code you entered is not valid. Please:\n\n"
            "🔑 Double-check the code for typos\n"
            "💬 Contact admin if you need a new code\n"
            "🔙 Or try again with the correct code\n\n"
            "Type your referral code again or use /start to go back to verification options.",
            parse_mode="Markdown"
        )

# =================== Customer Activity Tracking Functions ===================
def get_days_since_last_order(user_id):
    """Calculate days since last order, or days since verification if never ordered"""
    user_data = user_verification_data.get(user_id, {})
    last_order = user_data.get('last_order_date')
    
    if last_order:
        last_order_dt = datetime.fromisoformat(last_order)
        return (datetime.now() - last_order_dt).days
    else:
        # Never ordered - count from join date
        join_date_str = user_data.get('join_date')
        if join_date_str:
            join_dt = datetime.strptime(join_date_str, '%Y-%m-%d')
            return (datetime.now() - join_dt).days
        return 0

def get_activity_status(user_id):
    """Return activity status: 'active', 'cooling', 'at_risk', 'expired', or 'never_ordered'"""
    user_data = user_verification_data.get(user_id, {})
    total_orders = user_data.get('total_orders', 0)
    days_inactive = get_days_since_last_order(user_id)
    
    if total_orders == 0:
        return 'never_ordered'
    elif days_inactive <= 7:
        return 'active'
    elif days_inactive <= 19:
        return 'cooling'
    elif days_inactive <= 30:
        return 'at_risk'
    else:
        return 'expired'

def record_completed_order(user_id):
    """Update order tracking when user completes an order"""
    now = datetime.now().isoformat()
    
    if user_id not in user_verification_data:
        user_verification_data[user_id] = {}
    
    user_data = user_verification_data[user_id]
    
    # Set first order date if this is their first order
    if not user_data.get('first_order_date'):
        user_data['first_order_date'] = now
    
    # Update last order date and increment count
    user_data['last_order_date'] = now
    user_data['total_orders'] = user_data.get('total_orders', 0) + 1
    
    save_bot_data()
    print(f"📊 Recorded order for user {user_id}: Total orders = {user_data['total_orders']}")

def backfill_order_tracking():
    """Initialize order tracking fields from existing order history"""
    backfilled_count = 0
    hydrated_count = 0
    
    for user_id in verified_users:
        if user_id not in user_verification_data:
            user_verification_data[user_id] = {}
        
        user_data = user_verification_data[user_id]
        
        # Skip only if user has REAL order data (not None/0 placeholders)
        has_order_data = (
            user_data.get('total_orders', 0) > 0 or
            user_data.get('first_order_date') is not None or
            user_data.get('last_order_date') is not None
        )
        
        if has_order_data:
            continue
        
        # Try to hydrate from existing order history in user_orders
        user_order_history = user_orders.get(user_id, [])
        
        if user_order_history and len(user_order_history) > 0:
            # Extract order timestamps (orders are dicts with 'timestamp' field)
            order_timestamps = []
            for order in user_order_history:
                if isinstance(order, dict) and 'timestamp' in order:
                    order_timestamps.append(order['timestamp'])
            
            if order_timestamps:
                # Sort chronologically
                order_timestamps.sort()
                
                # Hydrate from history
                user_data['first_order_date'] = order_timestamps[0]
                user_data['last_order_date'] = order_timestamps[-1]
                user_data['total_orders'] = len(order_timestamps)
                hydrated_count += 1
            else:
                # No valid timestamps found - use defaults
                user_data['first_order_date'] = None
                user_data['last_order_date'] = None
                user_data['total_orders'] = 0
                backfilled_count += 1
        else:
            # No order history - use defaults
            user_data['first_order_date'] = None
            user_data['last_order_date'] = None
            user_data['total_orders'] = 0
            backfilled_count += 1
        
        # Always initialize grace period field
        if 'grace_period_extended_until' not in user_data:
            user_data['grace_period_extended_until'] = None
    
    # Save after full pass
    if backfilled_count > 0 or hydrated_count > 0:
        save_bot_data()
        print(f"🔄 Order tracking: Hydrated {hydrated_count} users from history, initialized {backfilled_count} new users")
    else:
        print(f"✅ All users already have order tracking data")

# =================== Enhanced Statistics Helper Functions ===================
def get_all_user_ids():
    """Get all unique user IDs across all data structures (canonical source)"""
    all_user_ids = set()
    all_user_ids.update(user_regions.keys())
    all_user_ids.update(user_verification_data.keys())
    all_user_ids.update(verified_users)
    return all_user_ids

def get_verified_unverified_counts():
    """Get counts of verified vs unverified users"""
    all_user_ids = get_all_user_ids()
    total_users = len(all_user_ids)
    verified_count = len(verified_users)
    unverified_count = total_users - verified_count
    return verified_count, unverified_count, total_users

def get_customer_health_breakdown():
    """Get breakdown of customer activity status"""
    active = cooling = at_risk = never_ordered = 0
    
    for user_id in verified_users:
        status = get_activity_status(user_id)
        if status == 'active':
            active += 1
        elif status == 'cooling':
            cooling += 1
        elif status == 'at_risk':
            at_risk += 1
        elif status == 'never_ordered':
            never_ordered += 1
    
    return {
        'active': active,
        'cooling': cooling,
        'at_risk': at_risk,
        'never_ordered': never_ordered
    }

def get_orders_by_timeframe():
    """Calculate orders for today, this week, this month"""
    now = datetime.now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - timedelta(days=now.weekday())
    month_start = today_start.replace(day=1)
    
    today_count = week_count = month_count = total_count = 0
    
    for user_id, orders in user_orders.items():
        for order in orders:
            total_count += 1
            if isinstance(order, dict) and 'timestamp' in order:
                try:
                    order_time = datetime.fromisoformat(order['timestamp'])
                    if order_time >= today_start:
                        today_count += 1
                    if order_time >= week_start:
                        week_count += 1
                    if order_time >= month_start:
                        month_count += 1
                except:
                    pass
    
    return {
        'today': today_count,
        'week': week_count,
        'month': month_count,
        'total': total_count
    }

def get_revenue_stats():
    """Calculate revenue metrics (requires parsing order totals)"""
    total_revenue = 0
    order_count = 0
    
    for user_id, orders in user_orders.items():
        for order in orders:
            order_count += 1
            if isinstance(order, dict) and 'total' in order:
                try:
                    total_revenue += float(order['total'])
                except:
                    pass
    
    avg_order_value = total_revenue / order_count if order_count > 0 else 0
    
    return {
        'total_revenue': total_revenue,
        'average_order_value': avg_order_value,
        'order_count': order_count
    }

def get_top_products(limit=3):
    """Get top selling products by order frequency"""
    product_counts = {}
    
    for user_id, orders in user_orders.items():
        for order in orders:
            if isinstance(order, dict) and 'items' in order:
                for item in order['items']:
                    # Handle both dict and string items
                    if isinstance(item, dict):
                        product_name = item.get('name', 'Unknown')
                        quantity = item.get('quantity', 1)
                    elif isinstance(item, str):
                        product_name = item
                        quantity = 1
                    else:
                        continue
                    
                    product_counts[product_name] = product_counts.get(product_name, 0) + quantity
    
    # Sort by count and return top N
    top_products = sorted(product_counts.items(), key=lambda x: x[1], reverse=True)[:limit]
    return top_products

def get_spin_wheel_stats():
    """Get spin wheel engagement statistics from database"""
    from bot.database import get_db_connection
    
    try:
        with get_db_connection() as conn:
            if not conn:
                return {
                    'total_spins': 0,
                    'total_prizes': 0,
                    'active_discounts': 0,
                    'users_with_spins': 0
                }
            
            cursor = conn.cursor()
            
            # Get total spins used across all users
            cursor.execute("SELECT COALESCE(SUM(total_spins_used), 0) FROM user_spins")
            total_spins = cursor.fetchone()[0]
            
            # Get users with available spins
            cursor.execute("SELECT COUNT(*) FROM user_spins WHERE spin_count > 0")
            users_with_spins = cursor.fetchone()[0]
            
            # Get total prizes won
            cursor.execute("SELECT COUNT(*) FROM spin_prizes")
            total_prizes = cursor.fetchone()[0]
            
            # Get active discount prizes (not expired)
            cursor.execute("""
                SELECT COUNT(*) FROM spin_prizes 
                WHERE prize_type = 'discount' AND expiry_time > NOW()
            """)
            active_discounts = cursor.fetchone()[0]
            
            return {
                'total_spins': total_spins,
                'total_prizes': total_prizes,
                'active_discounts': active_discounts,
                'users_with_spins': users_with_spins
            }
    except Exception as e:
        print(f"❌ Error getting spin stats: {e}")
        return {
            'total_spins': 0,
            'total_prizes': 0,
            'active_discounts': 0,
            'users_with_spins': 0
        }

def get_referral_stats():
    """Get referral system performance metrics"""
    total_referrers = len([r for r in referral_tracking.values() if r])
    total_referred = sum(len(refs) for refs in referral_tracking.values())
    
    # Count users with pending/claimed rewards
    users_with_rewards = len([r for r in user_referral_rewards.values() if r.get('pending_rewards') or r.get('claimed_rewards')])
    
    # Calculate conversion rate (referred users who verified)
    verified_referred = sum(1 for refs in referral_tracking.values() for ref in refs if ref in verified_users)
    conversion_rate = (verified_referred / total_referred * 100) if total_referred > 0 else 0
    
    return {
        'total_referrers': total_referrers,
        'total_referred': total_referred,
        'users_with_rewards': users_with_rewards,
        'conversion_rate': conversion_rate
    }

def get_notification_preferences():
    """Get notification settings breakdown"""
    total_users = len(verified_users)
    muted = sum(1 for user_id in verified_users if is_user_muted(user_id))
    auto_alerts_on = sum(1 for user_id in verified_users if user_reup_settings.get(user_id, {}).get('auto_alerts', True))
    shop_open_on = sum(1 for user_id in verified_users if user_reup_settings.get(user_id, {}).get('shop_open_alerts', True))
    shop_close_on = sum(1 for user_id in verified_users if user_reup_settings.get(user_id, {}).get('shop_close_alerts', True))
    fire_sale_on = sum(1 for user_id in verified_users if user_reup_settings.get(user_id, {}).get('fire_sale_alerts', True))
    
    return {
        'total': total_users,
        'muted': muted,
        'auto_alerts_enabled': auto_alerts_on,
        'shop_open_enabled': shop_open_on,
        'shop_close_enabled': shop_close_on,
        'fire_sale_enabled': fire_sale_on
    }

def get_orders_by_region():
    """Get order counts grouped by region"""
    region_order_counts = {}
    
    for user_id, orders in user_orders.items():
        user_region = user_regions.get(user_id, 'Unknown')
        region_order_counts[user_region] = region_order_counts.get(user_region, 0) + len(orders)
    
    # Sort by order count
    sorted_regions = sorted(region_order_counts.items(), key=lambda x: x[1], reverse=True)
    return sorted_regions

def get_active_regions_today():
    """Get regions with orders placed today"""
    now = datetime.now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    
    active_regions = set()
    
    for user_id, orders in user_orders.items():
        user_region = user_regions.get(user_id)
        if user_region:
            for order in orders:
                if isinstance(order, dict) and 'timestamp' in order:
                    try:
                        order_time = datetime.fromisoformat(order['timestamp'])
                        if order_time >= today_start:
                            active_regions.add(user_region)
                            break
                    except:
                        pass
    
    return list(active_regions)

def get_new_users_count(days=7):
    """Get count of users who joined in the last N days"""
    cutoff = datetime.now() - timedelta(days=days)
    new_users = 0
    
    # Use canonical user ID source to avoid missing users without regions
    for user_id in get_all_user_ids():
        user_data = user_verification_data.get(user_id, {})
        join_date_str = user_data.get('join_date')
        if join_date_str:
            try:
                join_date = datetime.strptime(join_date_str, '%Y-%m-%d')
                if join_date >= cutoff:
                    new_users += 1
            except:
                pass
    
    return new_users

# =================== Invite Friends Handler ===================
async def handle_invite_friends(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle invite friends callback - show simplified referral system"""
    query = update.callback_query
    await query.answer()
    
    user_id = query.from_user.id
    
    # Check verification status first - CRITICAL security check
    is_verified, verification_data, _ = check_verified_or_redirect(user_id)
    if not is_verified:
        message_text, keyboard = verification_data
        await query.edit_message_text(
            message_text,
            reply_markup=keyboard,
            parse_mode="Markdown"
        )
        return
    
    # Initialize rewards if needed
    initialize_user_rewards(user_id)
    
    # Clear old referral code format for existing users (temporary cleanup)
    if user_id in user_referral_codes and user_referral_codes[user_id].startswith("USER"):
        print(f"🔄 Clearing old format referral code for user {user_id}")
        del user_referral_codes[user_id]
        save_bot_data()
    
    # Generate unique referral code for this user
    referral_code = generate_referral_code(user_id)
    
    # Get bot username dynamically for direct link
    bot_info = await context.bot.get_me()
    bot_username = bot_info.username
    
    # Create proper deep link with referral code
    bot_link = f"https://t.me/{bot_username}?start={referral_code}"
    
    # Get referral and reward data
    referred_count = len(referral_tracking.get(user_id, []))
    rewards_data = user_referral_rewards.get(user_id, {})
    pending_rewards = rewards_data.get('pending_rewards', [])
    claimed_rewards = rewards_data.get('claimed_rewards', [])
    total_referred = rewards_data.get('total_referred', referred_count)
    
    # Create simplified sharing message
    share_text = (
        f"🎁 **Invite Friends & Earn Rewards**\n\n"
        f"**Your invite link:**\n"
        f"{bot_link}\n\n"
        f"**Your Code (tap to copy)** 📋\n"
        f"`{referral_code}`\n\n"
        f"**Share this link to get:**\n"
        f"• Friend makes 1st purchase = FREE 8th on your next order\n"
        f"• Every 3rd referral = FREE 7th upgrade\n"
    )
    
    # Create buttons
    buttons = []
    
    # Add claim buttons for pending rewards
    if pending_rewards:
        for i, reward in enumerate(pending_rewards[:2]):  # Show claim buttons for first 2
            reward_display = reward['type'].replace('_', ' ').title()
            buttons.append([InlineKeyboardButton(f"🎁 Claim {reward_display}", callback_data=f"claim_reward_{i}")])
    
    # Add view all rewards button if more than 2 pending
    if len(pending_rewards) > 2:
        buttons.append([InlineKeyboardButton("📋 All Rewards", callback_data="view_all_rewards")])
    
    # Add competition buttons
    is_enrolled = is_enrolled_in_competition(user_id)
    if not is_enrolled:
        buttons.append([InlineKeyboardButton("🏆 Join Monthly Competition", callback_data="ref:enroll_competition")])
    else:
        buttons.append([InlineKeyboardButton("🏆 View Leaderboard", callback_data="ref:leaderboard")])
    
    # Add stats button (shows count)
    total_stats = total_referred + len(pending_rewards) + len(claimed_rewards)
    buttons.append([InlineKeyboardButton(f"📊 View My Stats ({total_referred} friends)", callback_data="ref:view_stats")])
    
    buttons.append([InlineKeyboardButton("🔙 Menu", callback_data="main_menu")])
    
    # Handle media messages properly - can't edit text of media messages
    try:
        await query.edit_message_text(
            share_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    except Exception as e:
        if "no text in the message to edit" in str(e):
            # This is a media message, need to delete and send new text message
            print("🔄 Media message detected in invite friends - deleting and sending new text message")
            await query.message.delete()
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=share_text,
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="Markdown"
            )
        else:
            # Re-raise if it's a different error
            raise e

# =================== Referral Reward Claiming Handlers ===================
async def handle_claim_reward(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle claiming individual rewards"""
    query = update.callback_query
    user_id = query.from_user.id
    
    # Check verification
    is_verified, verification_data, _ = check_verified_or_redirect(user_id)
    if not is_verified:
        await query.answer()
        message_text, keyboard = verification_data
        await query.edit_message_text(message_text, reply_markup=keyboard, parse_mode="Markdown")
        return
    
    # Extract reward index from callback data
    try:
        reward_index = int(query.data.split('_')[-1])
    except (ValueError, IndexError):
        await query.answer("❌ Invalid reward selection")
        return
    
    # Get user's pending rewards
    rewards_data = user_referral_rewards.get(user_id, {})
    pending_rewards = rewards_data.get('pending_rewards', [])
    
    if reward_index >= len(pending_rewards):
        await query.answer("❌ Reward no longer available")
        return
    
    await query.answer()
    
    # Move reward from pending to claimed
    reward = pending_rewards.pop(reward_index)
    reward['claimed_date'] = datetime.now().isoformat()
    reward['status'] = 'claimed'
    
    # Update user rewards data
    initialize_user_rewards(user_id)
    user_referral_rewards[user_id]['claimed_rewards'].append(reward)
    
    # Save data
    save_bot_data()
    
    # Send admin notification about reward claim
    try:
        # Determine reward source for context
        reward_source = "Referral Milestone"
        if reward.get('type') == 'free_8th':
            reward_source = "Referral Purchase"
        elif reward.get('type') == 'free_7th':
            # Check if this was a milestone reward (every 3rd person)
            total_referrals = user_referral_rewards[user_id].get('total_referred', 0)
            if total_referrals % 3 == 0:
                ordinal_num = min(total_referrals, 12)
                ordinal = ["", "", "", "3rd", "", "", "6th", "", "", "9th", "", "", "12th"][ordinal_num]
                reward_source = f"{ordinal} Referral Milestone"
            else:
                reward_source = "Referral Milestone"
        
        # Prepare user info for admin notification
        admin_notification_data = {
            'user_id': user_id,
            'first_name': query.from_user.first_name or 'Unknown',
            'last_name': query.from_user.last_name or '',
            'username': query.from_user.username or ''
        }
        
        # Send admin notification (non-blocking)
        await send_admin_notification(
            context, 
            "reward_claimed", 
            admin_notification_data,
            reward_type=reward.get('type', 'Unknown'),
            reward_source=reward_source,
            claim_time=datetime.now().strftime('%Y-%m-%d %H:%M')
        )
    except Exception as e:
        print(f"⚠️ Failed to send admin notification for reward claim: {e}")
    
    # Create claim confirmation message
    reward_display = reward['type'].replace('_', ' ').title()
    claim_text = (
        f"✅ **Reward Claimed Successfully!**\n\n"
        f"🎁 **Reward:** {reward_display}\n"
        f"📅 **Earned:** {datetime.fromisoformat(reward['earned_date']).strftime('%m/%d/%Y')}\n"
        f"📅 **Claimed:** {datetime.now().strftime('%m/%d/%Y')}\n\n"
        f"🛒 **How to Redeem:**\n"
        f"• Mention this reward when placing your next order\n"
        f"• Tell the delivery person you have a \"{reward_display}\" reward\n"
        f"• Show this message as proof if needed\n\n"
        f"💡 **Important:** This is a one-time use reward that will be applied to your next qualifying order."
    )
    
    buttons = [
        [InlineKeyboardButton("🔙 Back to Rewards", callback_data="invite_friends")],
        [InlineKeyboardButton("🏠 Main Menu", callback_data="main_menu")]
    ]
    
    await query.edit_message_text(
        claim_text,
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="Markdown"
    )

async def handle_view_all_rewards(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle viewing all pending and claimed rewards"""
    query = update.callback_query
    await query.answer()
    
    user_id = query.from_user.id
    
    # Check verification
    is_verified, verification_data, _ = check_verified_or_redirect(user_id)
    if not is_verified:
        message_text, keyboard = verification_data
        await query.edit_message_text(message_text, reply_markup=keyboard, parse_mode="Markdown")
        return
    
    # Get all rewards data
    rewards_data = user_referral_rewards.get(user_id, {})
    pending_rewards = rewards_data.get('pending_rewards', [])
    claimed_rewards = rewards_data.get('claimed_rewards', [])
    
    view_text = f"📋 **All Your Referral Rewards**\n\n"
    
    # Show pending rewards
    if pending_rewards:
        view_text += f"🎁 **Pending Rewards ({len(pending_rewards)}):**\n"
        for i, reward in enumerate(pending_rewards):
            reward_icon = "🎁" if reward['type'] == "free_8th" else "🎉"
            earned_date = datetime.fromisoformat(reward['earned_date']).strftime('%m/%d/%Y')
            view_text += f"{i+1}. {reward_icon} {reward['type'].replace('_', ' ').title()} - {earned_date}\n"
        view_text += "\n"
    else:
        view_text += f"🎁 **No Pending Rewards**\n\n"
    
    # Show claimed rewards
    if claimed_rewards:
        view_text += f"✅ **Claimed Rewards ({len(claimed_rewards)}):**\n"
        for reward in claimed_rewards[-5:]:  # Show last 5
            reward_icon = "🎁" if reward['type'] == "free_8th" else "🎉"
            claimed_date = datetime.fromisoformat(reward['claimed_date']).strftime('%m/%d/%Y')
            view_text += f"• {reward_icon} {reward['type'].replace('_', ' ').title()} - {claimed_date}\n"
        if len(claimed_rewards) > 5:
            view_text += f"• ... and {len(claimed_rewards) - 5} more\n"
        view_text += "\n"
    else:
        view_text += f"✅ **No Claimed Rewards Yet**\n\n"
    
    view_text += f"🎯 **Keep referring friends to earn more rewards!**"
    
    # Create buttons - individual claim buttons for each pending reward
    buttons = []
    for i, reward in enumerate(pending_rewards[:5]):  # Show claim buttons for first 5
        reward_display = reward['type'].replace('_', ' ').title()
        buttons.append([InlineKeyboardButton(f"🎁 Claim {reward_display}", callback_data=f"claim_reward_{i}")])
    
    # Navigation buttons
    buttons.append([InlineKeyboardButton("🔙 Back to Invite Menu", callback_data="invite_friends")])
    
    await query.edit_message_text(
        view_text,
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="Markdown"
    )

async def handle_copy_invite_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle copy invite message button - show copy-ready format"""
    query = update.callback_query
    await query.answer()
    
    user_id = query.from_user.id
    
    # Check verification
    is_verified, verification_data, _ = check_verified_or_redirect(user_id)
    if not is_verified:
        message_text, keyboard = verification_data
        await query.edit_message_text(message_text, reply_markup=keyboard, parse_mode="Markdown")
        return
    
    # Get user's referral code
    referral_code = generate_referral_code(user_id)
    
    # Get bot username dynamically
    bot_info = await context.bot.get_me()
    bot_username = bot_info.username
    
    # Create proper deep link
    bot_link = f"https://t.me/{bot_username}?start={referral_code}"
    
    # Create simplified copy-ready message - focus only on share text
    copy_text = (
        f"💬 **Share Message:**\n\n"
        f"`Join TTK's Delivery, use my code {referral_code} for instant access!`\n\n"
        f"📝 **Instructions:**\n"
        f"• Tap the text above to select and copy\n"
        f"• Share with friends on social media, text, or anywhere!\n"
        f"• When they use your code, you both get rewards!"
    )
    
    buttons = [
        [InlineKeyboardButton("🔙 Back to Invite Menu", callback_data="invite_friends")],
        [InlineKeyboardButton("🏠 Main Menu", callback_data="main_menu")]
    ]
    
    # Handle media messages properly - can't edit text of media messages
    try:
        await query.edit_message_text(
            copy_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    except Exception as e:
        if "no text in the message to edit" in str(e):
            # This is a media message, need to delete and send new text message
            print("🔄 Media message detected in copy invite - deleting and sending new text message")
            await query.message.delete()
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=copy_text,
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="Markdown"
            )
        else:
            # Re-raise if it's a different error
            raise e

async def handle_referral_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle viewing referral stats"""
    query = update.callback_query
    await query.answer()
    
    user_id = query.from_user.id
    
    # Check verification
    is_verified, verification_data, _ = check_verified_or_redirect(user_id)
    if not is_verified:
        message_text, keyboard = verification_data
        await query.edit_message_text(message_text, reply_markup=keyboard, parse_mode="Markdown")
        return
    
    # Get referral data
    referred_count = len(referral_tracking.get(user_id, []))
    rewards_data = user_referral_rewards.get(user_id, {})
    pending_rewards = rewards_data.get('pending_rewards', [])
    claimed_rewards = rewards_data.get('claimed_rewards', [])
    total_referred = rewards_data.get('total_referred', referred_count)
    
    # Create stats message
    stats_text = (
        f"📊 **Your Referral Stats**\n\n"
        f"**Total friends:** {total_referred}\n"
        f"**Pending rewards:** {len(pending_rewards)}\n"
        f"**Claimed rewards:** {len(claimed_rewards)}\n"
    )
    
    buttons = [[InlineKeyboardButton("⬅️ Back to Invite", callback_data="invite_friends")]]
    
    await query.edit_message_text(
        stats_text,
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="Markdown"
    )

# =================== Monthly Competition Handlers ===================
# Track enrollment state
competition_enrollment_state = {}

async def handle_enroll_competition(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show enrollment form for monthly competition"""
    query = update.callback_query
    await query.answer()
    
    user_id = query.from_user.id
    
    # Check verification
    is_verified, verification_data, _ = check_verified_or_redirect(user_id)
    if not is_verified:
        message_text, keyboard = verification_data
        await query.edit_message_text(message_text, reply_markup=keyboard, parse_mode="Markdown")
        return
    
    # Set enrollment state
    competition_enrollment_state[user_id] = True
    
    enrollment_text = (
        f"🏆 **Monthly Referral Competition**\n\n"
        f"**Win hefty bonus rewards** by inviting the most users this month!\n\n"
        f"**How it works:**\n"
        f"• Invite friends using your referral link\n"
        f"• Track your rank on the public leaderboard\n"
        f"• Top referrers win prizes at month's end\n\n"
        f"**Privacy:**\n"
        f"There's a public leaderboard, so you may use a fake name or nickname for privacy.\n\n"
        f"**Enter your display name:**\n"
        f"(3-20 characters)"
    )
    
    buttons = [[InlineKeyboardButton("❌ Cancel", callback_data="invite_friends")]]
    
    await query.edit_message_text(
        enrollment_text,
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="Markdown"
    )

async def handle_competition_name_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Process display name input for competition enrollment"""
    user_id = update.message.from_user.id
    
    # Check if user is in enrollment state
    if user_id not in competition_enrollment_state:
        return
    
    display_name = update.message.text.strip()
    
    # Validate display name
    if len(display_name) < 3:
        await update.message.reply_text(
            "❌ Display name too short. Please enter at least 3 characters.",
            parse_mode="Markdown"
        )
        return
    
    if len(display_name) > 20:
        await update.message.reply_text(
            "❌ Display name too long. Please keep it under 20 characters.",
            parse_mode="Markdown"
        )
        return
    
    # Basic profanity filter (can be expanded)
    bad_words = ['fuck', 'shit', 'bitch', 'ass', 'damn', 'nigga', 'nigger', 'cunt']
    if any(word in display_name.lower() for word in bad_words):
        await update.message.reply_text(
            "❌ Please choose a more appropriate display name.",
            parse_mode="Markdown"
        )
        return
    
    # Enroll user
    success = enroll_in_competition(user_id, display_name)
    
    # Clear enrollment state
    del competition_enrollment_state[user_id]
    
    if success:
        success_text = (
            f"🎉 **Enrollment Successful!**\n\n"
            f"You're now competing as **{display_name}**\n\n"
            f"Start inviting friends to climb the leaderboard!\n"
            f"Every verified referral counts toward your monthly total."
        )
        
        buttons = [
            [InlineKeyboardButton("🏆 View Leaderboard", callback_data="ref:leaderboard")],
            [InlineKeyboardButton("🔙 Back to Invite", callback_data="invite_friends")]
        ]
        
        await update.message.reply_text(
            success_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    else:
        await update.message.reply_text(
            "❌ Failed to enroll. Please try again later.",
            parse_mode="Markdown"
        )

async def handle_leaderboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show monthly competition leaderboard"""
    query = update.callback_query
    await query.answer()
    
    user_id = query.from_user.id
    
    # Check verification
    is_verified, verification_data, _ = check_verified_or_redirect(user_id)
    if not is_verified:
        message_text, keyboard = verification_data
        await query.edit_message_text(message_text, reply_markup=keyboard, parse_mode="Markdown")
        return
    
    # Get leaderboard data
    leaderboard = get_competition_leaderboard(limit=10)
    user_rank = get_user_competition_rank(user_id)
    
    if not leaderboard:
        leaderboard_text = (
            f"🏆 **Monthly Leaderboard**\n\n"
            f"No competitors yet. Be the first to start inviting!\n\n"
            f"Invite friends to see your rank here."
        )
    else:
        leaderboard_text = f"🏆 **Monthly Leaderboard**\n\n"
        
        # Show user's rank if enrolled
        if user_rank:
            leaderboard_text += f"**Your Rank:** #{user_rank['rank']} with {user_rank['monthly_invites']} invites\n\n"
        
        leaderboard_text += "**Top Inviters:**\n"
        
        medal_emojis = ['🥇', '🥈', '🥉']
        for idx, entry in enumerate(leaderboard):
            rank = idx + 1
            medal = medal_emojis[idx] if idx < 3 else f"{rank}."
            leaderboard_text += f"{medal} {entry['display_name']} - {entry['monthly_invites']} invites\n"
    
    buttons = [[InlineKeyboardButton("🔙 Back to Invite", callback_data="invite_friends")]]
    
    await query.edit_message_text(
        leaderboard_text,
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="Markdown"
    )

# =================== Combo Deals System ===================
# Store combo deals created by admins

# =================== Admin Combo Template System ===================
# Dynamic combo templates created by admins only
combo_templates = []

# Admin combo template creation sessions
combo_template_sessions = {}

# Interactive combo builder sessions - tracks user's combo creation progress
interactive_combo_sessions = {}

# =================== Combo Display Functions ===================

def get_effective_item_price(item_data):
    """Get the effective price for an item accounting for fire sale discounts"""
    if not isinstance(item_data, dict):
        return 0  # Legacy items have no determinable price
    
    item_price = item_data.get('price', 0)
    is_combo = item_data.get('is_combo', False)
    
    # Combos and items with original_price already have discounts applied
    if is_combo or item_data.get('original_price'):
        return item_price
    
    # For regular items, apply fire sale discount if active
    if is_sale_active:
        # Get quantity type to determine discount
        item_quantity = item_data.get('quantity', '1')
        try:
            # Use fire sale discount system
            discounted_price = get_fire_sale_discounted_price(item_price, item_quantity)
            return discounted_price if discounted_price is not None else item_price
        except:
            # Fallback to original price if discount calculation fails
            return item_price
    
    return item_price

def calculate_cart_total(user_id):
    """Centralized cart total calculation that handles all cart item types and discounts consistently"""
    cart = user_cart.get(user_id, [])
    total = 0
    
    for item_data in cart:
        if isinstance(item_data, dict):
            # Use unified pricing logic that accounts for fire sale discounts
            effective_price = get_effective_item_price(item_data)
            total += effective_price
        else:
            # Legacy cart format - cannot reliably determine price
            # These should be migrated to new format when possible
            pass
    
    return total

def calculate_cart_total_with_discounts(user_id):
    """
    Enhanced cart total calculation that includes spin wheel discount breakdown.
    Returns a dict with:
    - subtotal: cart total before spin discounts
    - discount_lines: list of {id, amount, label} for each spin discount
    - total_discount: sum of all spin discounts applied
    - final_total: cart total after spin discounts (capped at 0)
    """
    # Calculate subtotal (fire sale discounts already applied via get_effective_item_price)
    subtotal = calculate_cart_total(user_id)
    
    # Get active spin discount prizes
    spin_discounts = get_active_spin_discounts(user_id)
    
    discount_lines = []
    total_discount = 0
    
    # Apply spin discounts (highest value first, capped at subtotal)
    for discount in spin_discounts:
        discount_amount = discount["amount"]
        
        # Cap discount at remaining subtotal
        remaining_subtotal = subtotal - total_discount
        applied_amount = min(discount_amount, remaining_subtotal)
        
        if applied_amount > 0:
            # Show actual applied amount in label (with partial indicator if capped)
            if applied_amount < discount_amount:
                label = f"Spin Reward (${ discount_amount} partial)"
            else:
                label = f"Spin Reward (${discount_amount})"
            
            discount_lines.append({
                "id": discount["id"],
                "amount": applied_amount,
                "label": label
            })
            total_discount += applied_amount
        
        # Stop if we've discounted to $0
        if total_discount >= subtotal:
            break
    
    final_total = max(0, subtotal - total_discount)
    
    return {
        "subtotal": subtotal,
        "discount_lines": discount_lines,
        "total_discount": total_discount,
        "final_total": final_total
    }

def get_available_categories_for_combos(user_id=None, is_admin=False):
    """Dynamically get all available product categories for combo creation"""
    # Get products with appropriate access level
    products_data = get_products_for_user(user_id)
    
    # Get all categories that have products (excluding the combo deals category itself)
    available_categories = []
    exclusive_categories = ['🧪 Syrup', '💊 Pills']  # Define which categories are exclusive
    
    for category, products in products_data.items():
        # Skip the combo deals category itself and empty categories
        if category == "🎉 Combo Deals" or not products:
            continue
            
        # For admin users, show all categories
        if is_admin:
            available_categories.append(category)
        else:
            # For regular users, only show categories they have access to
            # If it's an exclusive category, user needs hidden access
            if category in exclusive_categories:
                if user_id and user_id in hidden_unlocked:
                    available_categories.append(category)
            else:
                available_categories.append(category)
    
    return available_categories, exclusive_categories

def combo_contains_exclusive_items(combo_categories, exclusive_categories):
    """Check if a combo contains any exclusive categories"""
    return any(cat in exclusive_categories for cat in combo_categories)

def show_combo_templates():
    """Show only admin-created combo templates (not system-created ones)"""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    
    # Filter to only admin-created templates (not system-created)
    admin_templates = [t for t in combo_templates if t.get('created_by', 'admin') != 'system' and t.get('enabled', True)]
    
    if not admin_templates:
        # No admin combos available - show message
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🛍️ Browse Products", callback_data="browse_products")],
            [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
        ])
    
    # Show admin-created combos
    template_buttons = []
    for template in admin_templates:
        template_buttons.append([
            InlineKeyboardButton(
                f"{template['name']} - ${template['discount_amount']} off", 
                callback_data=f"combo_template_{template['id']}"
            )
        ])
    
    template_buttons.append([InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")])
    return InlineKeyboardMarkup(template_buttons)

def show_interactive_combo_menu(user_id=None):
    """Show interactive combo menu - only admin combos or fallback message"""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    
    # Filter to only admin-created templates (not system-created)
    admin_templates = [t for t in combo_templates if t.get('created_by', 'admin') != 'system' and t.get('enabled', True)]
    
    # Apply visibility filtering for exclusive items
    if user_id is not None:
        _, exclusive_categories = get_available_categories_for_combos(user_id)
        has_hidden_access = user_id in hidden_unlocked
        
        # Filter out combos with exclusive items if user doesn't have access
        if not has_hidden_access:
            visible_templates = []
            for template in admin_templates:
                template_categories = template.get('categories', [])
                if not combo_contains_exclusive_items(template_categories, exclusive_categories):
                    visible_templates.append(template)
            admin_templates = visible_templates
    
    if not admin_templates:
        # No admin combos - show message
        buttons = [
            [InlineKeyboardButton("🛍️ Browse Products", callback_data="browse_products")],
            [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
        ]
        return "🎮 **Combo Deals**\n\n⏳ **No current combo offers available**\n\nWe're working on new exciting combo deals!\nCheck back soon for amazing savings!\n\n💡 Browse our individual products in the meantime.", InlineKeyboardMarkup(buttons)
    
    # Show admin-created combos
    template_buttons = []
    for template in admin_templates:
        template_buttons.append([
            InlineKeyboardButton(
                f"{template['name']} - ${template['discount_amount']} off", 
                callback_data=f"combo_template_{template['id']}"
            )
        ])
    
    template_buttons.append([InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")])
    
    combo_text = f"🎮 **Available Combo Deals ({len(admin_templates)})**\n\n"
    combo_text += "Choose from our current combo offers:\n\n"
    
    for template in admin_templates:
        combo_text += f"💰 **{template['name']}** - Save ${template['discount_amount']}\n"
        combo_text += f"📝 {template.get('description', 'Special combo deal')}\n\n"
    
    return combo_text, InlineKeyboardMarkup(template_buttons)

# Example combo deal structure:
# {
#     'id': 'combo_001',
#     'name': 'Weekend Special',
#     'description': '2 Carts + Half Ounce Deal',
#     'price': 150,
#     'regular_price': 190,
#     'savings': 40,
#     'image_path': 'optional_image.jpg',  # Optional
#     'expires': '2025-09-10'  # Optional expiration date
# }

# =================== Product Creation System ===================
# User sessions for product creation
product_creation_sessions = {}

# User sessions for product deletion
product_deletion_sessions = {}

# Preset pricing for different categories and star ratings
PRESET_PRICES = {
    # Flower pricing (2-5 star ratings)
    'flower': {
        2: {  # 2-star pricing (budget tier)
            "🪙": 28,  # 7th  
            "🥝": 45,  # Half
            "🧅": 80, # Ounce
            "🧅🧅": 150, # 2oz
            "🍔": 200   # QP
        },
        3: {  # 3-star pricing
            "🎱": 20,  # 8th
            "🪙": 35,  # 7th  
            "🥝": 55,  # Half
            "🧅": 95, # Ounce
            "🧅🧅": 175, # 2oz
            "🍔": 250   # QP
        },
        4: {  # 4-star pricing
            "🎱": 30,  # 8th
            "🪙": 45,  # 7th
            "🥝": 65,  # Half
            "🧅": 125, # Ounce
            "🧅🧅": 200, # 2oz
            "🍔": 325   # QP
        },
        5: {  # 5-star pricing (premium)
            "🎱": 35,  # 8th
            "🪙": 55,  # 7th
            "🥝": 75, # Half
            "🧅": 145, # Ounce
            "🧅🧅": 225, # 2oz
            "🍔": 400   # QP
        }
    },
    # Cart pricing (2-5 star ratings)
    'carts': {
        2: {  # 2-star cart pricing (budget tier)
            "1pc": 30,
            "2pc": 60, 
            "3pc": 80,
            "4pc": 100,
            "5pc": 120,
            "10pc": 180,
            "25pc": 400
        },
        3: {  # 3-star cart pricing
            "1pc": 40,
            "2pc": 75, 
            "3pc": 100,
            "4pc": 125,
            "5pc": 150,
            "10pc": 225,
            "25pc": 500
        },
        4: {  # 4-star cart pricing  
            "1pc": 45,
            "2pc": 85, 
            "3pc": 115,
            "4pc": 145,
            "5pc": 170,
            "10pc": 260,
            "25pc": 575
        },
        5: {  # 5-star cart pricing (premium)
            "1pc": 50,
            "2pc": 95, 
            "3pc": 130,
            "4pc": 165,
            "5pc": 190,
            "10pc": 295,
            "25pc": 650
        }
    },
    # Pills pricing (2-5 star ratings)
    'pills': {
        '2': {  # 2 star preset (budget tier)
            "1": 10,
            "2": 18,
            "4": 30,
            "5": 35
        },
        '3': {  # 3 star preset
            "1": 15,
            "2": 25,
            "4": 40,
            "5": 45
        },
        '4': {  # 4 star preset
            "1": 20,
            "2": 35,
            "4": 55,
            "5": 60
        },
        '5': {  # 5 star preset
            "1": 30,
            "2": 45,
            "4": 70,
            "5": 85
        },
        'standard': {  # Keep old standard for backward compatibility
            "1": 15,
            "2": 25,
            "4": 40,
            "5": 45
        }
    },
    # Syrup pricing (two preset options)
    'syrup': {
        'purple': {
            "1line": 100,
            "2line": 160,
            "4lines": 300,
            "8lines": 600,
            "pint": 1100
        },
        'green': {
            "1line": 35,
            "2line": 50,
            "4lines": 80,
            "8lines": 140,
            "pint": 220
        }
    },
    # Pre-Rolls pricing (3-5 star ratings, quantities 1-8 pieces)
    'prerolls': {
        3: {  # 3-star pricing
            "1": 11,
            "2": 19,
            "3": 26,
            "4": 33,
            "5": 40,
            "8": 60
        },
        4: {  # 4-star pricing
            "1": 13,
            "2": 22,
            "3": 30,
            "4": 40,
            "5": 50,
            "8": 70
        },
        5: {  # 5-star pricing (premium)
            "1": 16,
            "2": 28,
            "3": 38,
            "4": 50,
            "5": 62,
            "8": 90
        }
    }
}

# =================== Database Pricing Functions ===================
def load_pricing_templates_from_db():
    """Load all pricing templates from database and return as dictionary structure similar to PRESET_PRICES"""
    try:
        with get_db_connection() as conn:
            if not conn:
                print("❌ Failed to connect to database, using fallback pricing")
                return None
            
            cursor = conn.cursor()
            cursor.execute("SELECT category, star_rating, quantity_key, price_value FROM pricing_templates")
            rows = cursor.fetchall()
            
            # Convert to dictionary structure like PRESET_PRICES
            pricing_data = {}
            for category, star_rating, quantity_key, price_value in rows:
                if category not in pricing_data:
                    pricing_data[category] = {}
                if star_rating not in pricing_data[category]:
                    pricing_data[category][star_rating] = {}
                pricing_data[category][star_rating][quantity_key] = float(price_value)
            
            print(f"✅ Loaded {len(rows)} pricing templates from database")
            return pricing_data
        
    except Exception as e:
        print(f"❌ Error loading pricing templates from database: {e}")
        return None

def get_price_from_db(category, star_rating, quantity_key):
    """Get a specific price from database"""
    try:
        with get_db_connection() as conn:
            if not conn:
                return None
            
            cursor = conn.cursor()
            cursor.execute("""
                SELECT price_value FROM pricing_templates 
                WHERE category = %s AND star_rating = %s AND quantity_key = %s
            """, (category, str(star_rating), quantity_key))
            
            result = cursor.fetchone()
            
            return float(result[0]) if result else None
        
    except Exception as e:
        print(f"❌ Error getting price from database: {e}")
        return None

def update_price_in_db(category, star_rating, quantity_key, price_value):
    """Update or insert a price in the database"""
    try:
        with get_db_connection() as conn:
            if not conn:
                return False
            
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO pricing_templates (category, star_rating, quantity_key, price_value, updated_at)
                VALUES (%s, %s, %s, %s, NOW())
                ON CONFLICT (category, star_rating, quantity_key) 
                DO UPDATE SET price_value = EXCLUDED.price_value, updated_at = NOW()
            """, (category, str(star_rating), quantity_key, float(price_value)))
            
            conn.commit()
            
            print(f"✅ Updated price: {category} {star_rating} {quantity_key} = ${price_value}")
            return True
        
    except Exception as e:
        print(f"❌ Error updating price in database: {e}")
        return False

def delete_price_from_db(category, star_rating, quantity_key):
    """Delete a specific price from the database"""
    try:
        with get_db_connection() as conn:
            if not conn:
                return False
            
            cursor = conn.cursor()
            cursor.execute("""
                DELETE FROM pricing_templates 
                WHERE category = %s AND star_rating = %s AND quantity_key = %s
            """, (category, str(star_rating), quantity_key))
            
            conn.commit()
            rows_affected = cursor.rowcount
            
            if rows_affected > 0:
                print(f"✅ Deleted price: {category} {star_rating} {quantity_key}")
                return True
            else:
                print(f"⚠️ No price found to delete: {category} {star_rating} {quantity_key}")
                return False
        
    except Exception as e:
        print(f"❌ Error deleting price from database: {e}")
        return False

# Global variable to cache loaded pricing templates
_pricing_templates_cache = None
_cache_last_updated = None

def get_pricing_templates(use_cache=True, cache_timeout_minutes=5):
    """Get pricing templates from database with optional caching"""
    global _pricing_templates_cache, _cache_last_updated
    
    # Check if we should use cache
    if use_cache and _pricing_templates_cache is not None and _cache_last_updated is not None:
        if (datetime.now() - _cache_last_updated).total_seconds() < (cache_timeout_minutes * 60):
            return _pricing_templates_cache
    
    # Load from database
    pricing_data = load_pricing_templates_from_db()
    
    if pricing_data is not None:
        # Update cache
        _pricing_templates_cache = pricing_data
        _cache_last_updated = datetime.now()
        return pricing_data
    else:
        # Fallback to hardcoded PRESET_PRICES if database fails
        print("⚠️ Using fallback PRESET_PRICES due to database failure")
        return PRESET_PRICES

def invalidate_pricing_cache():
    """Invalidate the pricing templates cache to force reload from database"""
    global _pricing_templates_cache, _cache_last_updated
    _pricing_templates_cache = None
    _cache_last_updated = None
    print("🔄 Pricing templates cache invalidated")

def update_pricing_template(category, star_rating, quantity_key, price):
    """Update a specific pricing template in the database"""
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cursor:
                # Check if the pricing template exists
                cursor.execute("""
                    SELECT id FROM pricing_templates 
                    WHERE category = %s AND star_rating = %s AND quantity_key = %s
                """, (category, star_rating, quantity_key))
                
                existing = cursor.fetchone()
                
                if existing:
                    # Update existing entry
                    cursor.execute("""
                        UPDATE pricing_templates 
                        SET price = %s, updated_at = NOW()
                        WHERE category = %s AND star_rating = %s AND quantity_key = %s
                    """, (price, category, star_rating, quantity_key))
                else:
                    # Insert new entry
                    cursor.execute("""
                        INSERT INTO pricing_templates (category, star_rating, quantity_key, price)
                        VALUES (%s, %s, %s, %s)
                    """, (category, star_rating, quantity_key, price))
                
                conn.commit()
                invalidate_pricing_cache()  # Clear cache after update
                return True
    except Exception as e:
        print(f"Error updating pricing template: {e}")
        return False

def delete_pricing_template(category, star_rating, quantity_key):
    """Delete a specific pricing template from the database"""
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute("""
                    DELETE FROM pricing_templates 
                    WHERE category = %s AND star_rating = %s AND quantity_key = %s
                """, (category, star_rating, quantity_key))
                conn.commit()
                if cursor.rowcount > 0:
                    invalidate_pricing_cache()  # Clear cache after deletion
                return cursor.rowcount > 0
    except Exception as e:
        print(f"Error deleting pricing template: {e}")
        return False

def list_pricing_templates_admin():
    """Get all pricing templates for admin view"""
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT category, star_rating, quantity_key, price, created_at, updated_at
                    FROM pricing_templates 
                    ORDER BY category, star_rating, quantity_key
                """)
                return cursor.fetchall()
    except Exception as e:
        print(f"Error listing pricing templates: {e}")
        return []

def create_preset_prices_text(category, preset_key):
    """Generate price list text for preset based on category - now loads from database"""
    # Get pricing templates from database
    pricing_templates = get_pricing_templates()
    
    if category == 'flower':
        # Convert preset_key to appropriate type
        try:
            preset_int = int(preset_key)
            prices = pricing_templates['flower'].get(preset_int, {})
        except:
            prices = pricing_templates['flower'].get(str(preset_key), {})
        return [
            f"🎱 ${prices.get('🎱', 35)} (3.5g)",
            f"🪙 ${prices.get('🪙', 55)} (7g)", 
            f"🥝 ${prices.get('🥝', 95)} (14g)",
            f"🧅 ${prices.get('🧅', 180)} (28g)",
            f"🧅🧅 ${prices.get('🧅🧅', 320)} (56g)",
            f"🍔 ${prices.get('🍔', 550)} (QP)"
        ]
    elif category == 'carts':
        # Convert preset_key to appropriate type
        try:
            preset_int = int(preset_key)
            prices = pricing_templates['carts'].get(preset_int, {})
        except:
            prices = pricing_templates['carts'].get(str(preset_key), {})
        return [
            f"1pc ${prices.get('1pc', 40)}",
            f"2pc ${prices.get('2pc', 75)}",
            f"3pc ${prices.get('3pc', 100)}",
            f"4pc ${prices.get('4pc', 125)}",
            f"5pc ${prices.get('5pc', 150)}",
            f"10pc ${prices.get('10pc', 225)}",
            f"25pc ${prices.get('25pc', 500)}"
        ]
    elif category == 'pills':
        # Convert preset_key to string
        preset_str = str(preset_key)
        prices = pricing_templates['pills'].get(preset_str, pricing_templates['pills'].get('3', {}))
        return [
            f"1 pill ${prices.get('1', 15)}",
            f"2 pills ${prices.get('2', 25)}",
            f"4 pills ${prices.get('4', 40)}",
            f"5 pills ${prices.get('5', 45)}"
        ]
    elif category == 'syrup':
        if preset_key == "purple":
            prices = pricing_templates['syrup'].get('purple', {})
            return [
                f"1 line ${prices.get('1line', 100)}",
                f"2 line ${prices.get('2line', 160)}",
                f"4 lines ${prices.get('4lines', 300)}",
                f"8 lines ${prices.get('8lines', 600)}",
                f"Pint ${prices.get('pint', 1100)}"
            ]
        elif preset_key == "green":
            prices = pricing_templates['syrup'].get('green', {})
            return [
                f"1 line ${prices.get('1line', 35)}",
                f"2 lines ${prices.get('2line', 50)}",
                f"4 lines ${prices.get('4lines', 80)}",
                f"8 lines ${prices.get('8lines', 140)}",
                f"Pint ${prices.get('pint', 220)}"
            ]
        else:
            # Default to purple if no preset specified
            prices = pricing_templates['syrup'].get('purple', {})
            return [
                f"1 line ${prices.get('1line', 100)}",
                f"2 line ${prices.get('2line', 160)}",
                f"4 lines ${prices.get('4lines', 300)}",
                f"8 lines ${prices.get('8lines', 600)}",
                f"Pint ${prices.get('pint', 1100)}"
            ]
    elif category == 'prerolls':
        # Pre-roll piece-based pricing
        try:
            preset_int = int(preset_key)
            prices = pricing_templates['prerolls'].get(preset_int, {})
        except:
            prices = pricing_templates['prerolls'].get(str(preset_key), {})
        return [
            f"${prices.get('1', 20)} (1pc)",
            f"${prices.get('2', 35)} (2pc)",
            f"${prices.get('3', 55)} (3pc)",
            f"${prices.get('4', 95)} (4pc)",
            f"${prices.get('5', 175)} (5pc)",
            f"${prices.get('8', 250)} (8pc)"
        ]
    else:
        # Fallback to flower 3-star
        prices = pricing_templates['flower'].get(3, {})
        return [
            f"🎱 ${prices.get('🎱', 35)} (3.5g)",
            f"🪙 ${prices.get('🪙', 55)} (7g)", 
            f"🥝 ${prices.get('🥝', 95)} (14g)",
            f"🧅 ${prices.get('🧅', 180)} (28g)",
            f"🧅🧅 ${prices.get('🧅🧅', 320)} (56g)",
            f"🍔 ${prices.get('🍔', 550)} (QP)"
        ]

# Product detection functions (now imported from bot.utils)

def format_price_with_fire_sale(price_str, quantity_key, product_prices=None):
    """Format price with fire sale discount if active"""
    global is_sale_active
    
    if not is_sale_active or not price_str or price_str == "":
        return price_str
    
    # Extract numeric price from price string (e.g., "$55" -> 55)
    price_match = re.search(r'\$([0-9,]+)', price_str)
    if not price_match:
        return price_str
    
    original_price = int(price_match.group(1).replace(',', ''))
    
    # Direct discount mapping based on quantity type
    discount = 0
    if quantity_key in ['8th', '7th']:  # Eighths & Quarters
        discount = fire_sale_discounts['eighths_quarters']
    elif quantity_key in ['half']:  # Halfs
        discount = fire_sale_discounts['halfs']
    elif quantity_key in ['ounce', 'oz']:  # Ounces
        discount = fire_sale_discounts['ounces']
    elif quantity_key in ['2oz']:  # 2 Ounces
        discount = fire_sale_discounts['two_ounces']
    elif quantity_key in ['qp']:  # Quarter pounds
        discount = fire_sale_discounts['qps_hps']
    elif quantity_key.endswith('pc'):  # Carts
        discount = fire_sale_discounts['carts_others']
    elif quantity_key in ['1', '2', '4', '5']:  # Pills
        discount = fire_sale_discounts['pills']
    elif quantity_key in ['1line', '2line', '4lines', '8lines', '1l', '2l', '4l', '8l', 'pint']:  # Syrup
        discount = fire_sale_discounts['syrup']
    else:
        # Fallback for other products
        discount = fire_sale_discounts['carts_others']
    
    fire_sale_price = max(1, original_price - discount)  # Minimum $1
    
    # Format with Unicode strikethrough original and new price
    original_with_strike = apply_strikethrough(f"${original_price}")
    return f"{original_with_strike} ${fire_sale_price}"

def get_fire_sale_discounted_price(original_price, quantity_key):
    """Get the actual discounted price number for cart calculations"""
    global is_sale_active
    
    if not is_sale_active or not original_price:
        return original_price
    
    # Direct discount mapping based on quantity type
    discount = 0
    if quantity_key in ['8th', '7th']:  # Eighths & Quarters
        discount = fire_sale_discounts['eighths_quarters']
    elif quantity_key in ['half']:  # Halfs
        discount = fire_sale_discounts['halfs']
    elif quantity_key in ['ounce', 'oz']:  # Ounces
        discount = fire_sale_discounts['ounces']
    elif quantity_key in ['2oz']:  # 2 Ounces
        discount = fire_sale_discounts['two_ounces']
    elif quantity_key in ['qp']:  # Quarter pounds
        discount = fire_sale_discounts['qps_hps']
    elif quantity_key.endswith('pc'):  # Carts
        discount = fire_sale_discounts['carts_others']
    elif quantity_key in ['1', '2', '4', '5']:  # Pills
        discount = fire_sale_discounts['pills']
    elif quantity_key in ['1line', '2line', '4lines', '8lines', '1l', '2l', '4l', '8l', 'pint']:  # Syrup
        discount = fire_sale_discounts['syrup']
    else:
        # Fallback for other products
        discount = fire_sale_discounts['carts_others']
    
    return max(1, original_price - discount)  # Minimum $1

def generate_quantity_buttons(product_type: str, product_name: str, category: str, index: int, product_prices=None, product_grade=None, disabled_quantities=None):
    """Generate category-specific quantity buttons with pricing display"""
    safe_name = product_name.replace(" ", "_").replace("-", "_").replace("(", "").replace(")", "")
    
    # Handle disabled quantities
    if disabled_quantities is None:
        disabled_quantities = []
    
    # Extract prices from product pricing data
    prices = {}
    if product_prices:
        for price_line in product_prices:
            if "🎱" in price_line:  # 8th
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['8th'] = f"${price_match.group(1)}" if price_match else ""
            elif "🪙" in price_line:  # 7th
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['7th'] = f"${price_match.group(1)}" if price_match else ""
            elif "🥝" in price_line:  # Half
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['half'] = f"${price_match.group(1)}" if price_match else ""
            elif "🧅🧅" in price_line:  # 2oz
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['2oz'] = f"${price_match.group(1)}" if price_match else ""
            elif "🧅" in price_line and "🧅🧅" not in price_line:  # Single ounce
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['ounce'] = f"${price_match.group(1)}" if price_match else ""
            elif "🍔" in price_line:  # Quarter Pound
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['qp'] = f"${price_match.group(1)}" if price_match else ""
            elif re.search(r"\b1\s*pc\b", price_line, re.I):  # Cart 1pc - new format
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['1pc'] = f"${price_match.group(1)}" if price_match else ""
            elif re.search(r"\b2\s*pc\b", price_line, re.I):  # Cart 2pc - new format
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['2pc'] = f"${price_match.group(1)}" if price_match else ""
            elif re.search(r"\b3\s*pc\b", price_line, re.I):  # Cart 3pc - new format
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['3pc'] = f"${price_match.group(1)}" if price_match else ""
            elif re.search(r"\b4\s*pc\b", price_line, re.I):  # Cart 4pc - new format
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['4pc'] = f"${price_match.group(1)}" if price_match else ""
            elif "3 for" in price_line:  # Cart 3pc - old format fallback
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['3pc'] = f"${price_match.group(1)}" if price_match else ""
            elif "4 for" in price_line:  # Cart 4pc - old format fallback
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['4pc'] = f"${price_match.group(1)}" if price_match else ""
            elif "1 for" in price_line:  # Cart 1pc - old format fallback
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['1pc'] = f"${price_match.group(1)}" if price_match else ""
            elif "2 for" in price_line:  # Cart 2pc - old format fallback
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['2pc'] = f"${price_match.group(1)}" if price_match else ""
            elif re.search(r"\b5\s*pc\b", price_line, re.I):  # Cart 5pc - new format
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['5pc'] = f"${price_match.group(1)}" if price_match else ""
            elif "10pc" in price_line:  # Cart 10pc - new format
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['10pc'] = f"${price_match.group(1)}" if price_match else ""
            elif "25pc" in price_line:  # Cart 25pc - new format
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['25pc'] = f"${price_match.group(1)}" if price_match else ""
            # Syrup prices
            elif "1 line" in price_line and "2 line" not in price_line:  # 1 line
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['1l'] = f"${price_match.group(1)}" if price_match else ""
            elif "2 line" in price_line:  # 2 lines  
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['2l'] = f"${price_match.group(1)}" if price_match else ""
            elif "4 line" in price_line:  # 4 lines
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['4l'] = f"${price_match.group(1)}" if price_match else ""
            elif "8 line" in price_line:  # 8 lines
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['8l'] = f"${price_match.group(1)}" if price_match else ""
            elif "Pint" in price_line:  # Pint
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['pint'] = f"${price_match.group(1)}" if price_match else ""
            # Pill prices
            elif "1 pill" in price_line and "2 pill" not in price_line:  # 1 pill
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['1'] = f"${price_match.group(1)}" if price_match else ""
            elif "2 pill" in price_line:  # 2 pills
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['2'] = f"${price_match.group(1)}" if price_match else ""
            elif "4 pill" in price_line:  # 4 pills
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['4'] = f"${price_match.group(1)}" if price_match else ""
            elif "5 pill" in price_line:  # 5 pills
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['5'] = f"${price_match.group(1)}" if price_match else ""
    
    if product_type == "flower" or product_type == "shrooms":
        buttons = []
        if '8th' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"8th 🎱 {format_price_with_fire_sale(prices.get('8th', ''), '8th')}".strip(), callback_data=f'qty_8th_{safe_name}_{category}_{index}')])
        if '7th' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"7th 🪙 {format_price_with_fire_sale(prices.get('7th', ''), '7th')}".strip(), callback_data=f'qty_7th_{safe_name}_{category}_{index}')])
        if 'half' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"Half 🥝 {format_price_with_fire_sale(prices.get('half', ''), 'half')}".strip(), callback_data=f'qty_half_{safe_name}_{category}_{index}')])
        if 'ounce' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"Ounce 🧅 {format_price_with_fire_sale(prices.get('ounce', ''), 'ounce')}".strip(), callback_data=f'qty_oz_{safe_name}_{category}_{index}')])
        if '2oz' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"2oz 🧅🧅 {format_price_with_fire_sale(prices.get('2oz', ''), '2oz')}".strip(), callback_data=f'qty_2oz_{safe_name}_{category}_{index}')])
        if 'qp' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"Qp 🍔 {format_price_with_fire_sale(prices.get('qp', ''), 'qp')}".strip(), callback_data=f'qty_qp_{safe_name}_{category}_{index}')])
        return buttons
    elif product_type == "carts":
        # If no cart prices found, use preset pricing based on star count
        if not any(prices.get(qty) for qty in ['1pc', '2pc', '3pc', '4pc', '5pc', '10pc', '25pc']):
            # Count stars from product grade to determine star level
            star_count = 3  # Default to 3-star
            if product_grade:
                star_count = product_grade.count('⭐')
                if star_count < 3:
                    star_count = 3  # Minimum 3 stars
                elif star_count > 5:
                    star_count = 5  # Maximum 5 stars
            
            # Use preset pricing based on star count from database
            pricing_templates = get_pricing_templates()
            preset_prices = pricing_templates['carts'].get(star_count, pricing_templates['carts'].get(3, {}))
            prices['1pc'] = f"${preset_prices['1pc']}"
            prices['2pc'] = f"${preset_prices['2pc']}"
            prices['3pc'] = f"${preset_prices['3pc']}"
            prices['4pc'] = f"${preset_prices['4pc']}"
            prices['5pc'] = f"${preset_prices['5pc']}"
            prices['10pc'] = f"${preset_prices['10pc']}"
            prices['25pc'] = f"${preset_prices['25pc']}"
        
        buttons = []
        if '1pc' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"1pc {format_price_with_fire_sale(prices.get('1pc', ''), '1pc')}".strip(), callback_data=f'qty_1pc_{safe_name}_{category}_{index}')])
        if '2pc' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"2pc {format_price_with_fire_sale(prices.get('2pc', ''), '2pc')}".strip(), callback_data=f'qty_2pc_{safe_name}_{category}_{index}')])
        if '3pc' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"3pc {format_price_with_fire_sale(prices.get('3pc', ''), '3pc')}".strip(), callback_data=f'qty_3pc_{safe_name}_{category}_{index}')])
        if '4pc' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"4pc {format_price_with_fire_sale(prices.get('4pc', ''), '4pc')}".strip(), callback_data=f'qty_4pc_{safe_name}_{category}_{index}')])
        if '5pc' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"5pc {format_price_with_fire_sale(prices.get('5pc', ''), '5pc')}".strip(), callback_data=f'qty_5pc_{safe_name}_{category}_{index}')])
        if '10pc' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"10pc {format_price_with_fire_sale(prices.get('10pc', ''), '10pc')}".strip(), callback_data=f'qty_10pc_{safe_name}_{category}_{index}')])
        if '25pc' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"25pc {format_price_with_fire_sale(prices.get('25pc', ''), '25pc')}".strip(), callback_data=f'qty_25pc_{safe_name}_{category}_{index}')])
        buttons.append([InlineKeyboardButton("Bulk 📦", callback_data=f'bulk_cart_{safe_name}_{category}_{index}')])
        return buttons
    elif product_type == "pills":
        # If no pill prices found, use preset pricing based on star count
        if not any(prices.get(qty) for qty in ['1', '2', '4', '5']):
            # Count stars from product grade to determine star level
            star_count = 3  # Default to 3-star
            if product_grade:
                star_count = product_grade.count('⭐')
                if star_count < 3:
                    star_count = 3  # Minimum 3 stars
                elif star_count > 5:
                    star_count = 5  # Maximum 5 stars
            
            # Use preset pricing based on star count from database
            pricing_templates = get_pricing_templates()
            preset_prices = pricing_templates['pills'].get(str(star_count), pricing_templates['pills'].get('3', {}))
            prices['1'] = f"${preset_prices['1']}"
            prices['2'] = f"${preset_prices['2']}"
            prices['4'] = f"${preset_prices['4']}"
            prices['5'] = f"${preset_prices['5']}"
        
        buttons = []
        if '1' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"1 {format_price_with_fire_sale(prices.get('1', ''), '1')}".strip(), callback_data=f'qty_1_{safe_name}_{category}_{index}')])
        if '2' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"2 {format_price_with_fire_sale(prices.get('2', ''), '2')}".strip(), callback_data=f'qty_2_{safe_name}_{category}_{index}')])
        if '4' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"4 {format_price_with_fire_sale(prices.get('4', ''), '4')}".strip(), callback_data=f'qty_4_{safe_name}_{category}_{index}')])
        if '5' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"5 {format_price_with_fire_sale(prices.get('5', ''), '5')}".strip(), callback_data=f'qty_5_{safe_name}_{category}_{index}')])
        buttons.append([InlineKeyboardButton("Bulk 💊", callback_data=f'bulk_pills_{safe_name}_{category}_{index}')])
        return buttons
    elif product_type == "syrup":
        # If no syrup prices found, use preset pricing based on purple (default)
        if not any(prices.get(qty) for qty in ['1l', '2l', '4l', '8l', 'pint']):
            # Use preset pricing - default to purple from database
            pricing_templates = get_pricing_templates()
            preset_prices = pricing_templates['syrup'].get('purple', {})
            prices['1l'] = f"${preset_prices['1line']}"
            prices['2l'] = f"${preset_prices['2line']}"
            prices['4l'] = f"${preset_prices['4lines']}"
            prices['8l'] = f"${preset_prices['8lines']}"
            prices['pint'] = f"${preset_prices['pint']}"
        
        buttons = []
        if '1l' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"1 line {format_price_with_fire_sale(prices.get('1l', ''), '1l')}".strip(), callback_data=f'qty_1l_{safe_name}_{category}_{index}')])
        if '2l' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"2 lines {format_price_with_fire_sale(prices.get('2l', ''), '2l')}".strip(), callback_data=f'qty_2l_{safe_name}_{category}_{index}')])
        if '4l' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"4 lines {format_price_with_fire_sale(prices.get('4l', ''), '4l')}".strip(), callback_data=f'qty_4l_{safe_name}_{category}_{index}')])
        if '8l' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"8 lines {format_price_with_fire_sale(prices.get('8l', ''), '8l')}".strip(), callback_data=f'qty_8l_{safe_name}_{category}_{index}')])
        if 'pint' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"Pint 🧪 {format_price_with_fire_sale(prices.get('pint', ''), 'pint')}".strip(), callback_data=f'qty_pint_{safe_name}_{category}_{index}')])
        return buttons
    elif product_type == "prerolls":
        # Pre-Rolls pricing - quantities 1-5 and 8 pieces based on star rating
        # If no prices found in product data, use preset pricing based on star count
        if not any(prices.get(qty) for qty in ['1', '2', '3', '4', '5', '8']):
            # Count stars from product grade to determine star level
            star_count = 3  # Default to 3-star
            if product_grade:
                star_count = product_grade.count('⭐')
                if star_count < 3:
                    star_count = 3  # Minimum 3 stars
                elif star_count > 5:
                    star_count = 5  # Maximum 5 stars
            
            # Use preset pricing based on star count from database
            pricing_templates = get_pricing_templates()
            # Try integer key first, then string key as fallback
            preset_prices = pricing_templates['prerolls'].get(star_count) or pricing_templates['prerolls'].get(str(star_count)) or pricing_templates['prerolls'].get(3, {})
            prices['1'] = f"${preset_prices.get('1', 13)}"
            prices['2'] = f"${preset_prices.get('2', 22)}"
            prices['3'] = f"${preset_prices.get('3', 30)}"
            prices['4'] = f"${preset_prices.get('4', 40)}"
            prices['5'] = f"${preset_prices.get('5', 50)}"
            prices['8'] = f"${preset_prices.get('8', 70)}"
        
        buttons = []
        if '1' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"1 Pre-Roll {format_price_with_fire_sale(prices.get('1', ''), '1')}".strip(), callback_data=f'qty_1_{safe_name}_{category}_{index}')])
        if '2' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"2 Pre-Rolls {format_price_with_fire_sale(prices.get('2', ''), '2')}".strip(), callback_data=f'qty_2_{safe_name}_{category}_{index}')])
        if '3' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"3 Pre-Rolls {format_price_with_fire_sale(prices.get('3', ''), '3')}".strip(), callback_data=f'qty_3_{safe_name}_{category}_{index}')])
        if '4' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"4 Pre-Rolls {format_price_with_fire_sale(prices.get('4', ''), '4')}".strip(), callback_data=f'qty_4_{safe_name}_{category}_{index}')])
        if '5' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"5 Pre-Rolls {format_price_with_fire_sale(prices.get('5', ''), '5')}".strip(), callback_data=f'qty_5_{safe_name}_{category}_{index}')])
        if '8' not in disabled_quantities:
            buttons.append([InlineKeyboardButton(f"8 Pre-Rolls {format_price_with_fire_sale(prices.get('8', ''), '8')}".strip(), callback_data=f'qty_8_{safe_name}_{category}_{index}')])
        return buttons
    else:
        return [
            [InlineKeyboardButton("Add 1", callback_data=f'qty_1_{safe_name}_{category}_{index}')],
            [InlineKeyboardButton("Add 2", callback_data=f'qty_2_{safe_name}_{category}_{index}')],
            [InlineKeyboardButton("Add 3", callback_data=f'qty_3_{safe_name}_{category}_{index}')]
        ]


# =================== Product Availability Validation ===================

def ensure_product_available(product_data, context_description="operation"):
    """
    Centralized server-side product availability enforcement
    Returns True if product is available, False if disabled
    """
    if product_data and product_data.get('disabled', False):
        print(f"🚫 Blocked disabled product {product_data.get('name', 'Unknown')} from {context_description}")
        return False
    return True

def sanitize_cart(user_id):
    """
    Centralized cart sanitization: removes disabled products and returns summary
    Returns: (valid_cart, removed_items_list, total_removed_count)
    """
    if user_id not in user_cart:
        return [], [], 0
    
    cart = user_cart[user_id]
    valid_cart = []
    removed_items = []
    total_removed = 0
    
    for item_data in cart:
        if isinstance(item_data, dict):
            item_name = item_data.get('name', 'Unknown Item')
            original_name = item_data.get('original_name', item_name)
            is_combo = item_data.get('is_combo', False)
            item_disabled = False
            
            if not is_combo:
                # Check individual products from database
                products_data = load_products_from_database()
                if products_data:
                    for category, products in products_data.items():
                        for product in products:
                            if product['original_name'] == original_name and product.get('disabled', False):
                                removed_items.append(f"❌ {original_name}")
                                item_disabled = True
                                total_removed += 1
                                break
                        if item_disabled:
                            break
            else:
                # Check combo components from database
                products_data = load_products_from_database()
                if products_data:
                    combo_items = item_data.get('items', [])
                    for combo_item in combo_items:
                        combo_product_name = combo_item.get('name', '')
                        for category, products in products_data.items():
                            for product in products:
                                if product['original_name'] == combo_product_name and product.get('disabled', False):
                                    removed_items.append(f"❌ {item_name} (contains disabled {combo_product_name})")
                                    item_disabled = True
                                    total_removed += 1
                                    break
                            if item_disabled:
                                break
                        if item_disabled:
                            break
            
            if not item_disabled:
                valid_cart.append(item_data)
        else:
            valid_cart.append(item_data)
    
    # Update user cart if items were removed
    if total_removed > 0:
        user_cart[user_id] = valid_cart
        save_bot_data()
        print(f"🧹 Sanitized cart for user {user_id}: removed {total_removed} disabled items")
    
    return valid_cart, removed_items, total_removed

# =================== Canonical Price Lookup System ===================

def get_canonical_price(product_data, unit_key, category=None):
    """
    Canonical price lookup function - SINGLE SOURCE OF TRUTH for all pricing
    Returns price as float or None if not found
    
    Args:
        product_data: Product dict with 'prices' field
        unit_key: Unit to find (e.g., '1pc', '2pc', 'oz', '8th', 'half')
        category: Product category for fallback pricing
    """
    try:
        # Server-side enforcement: Refuse disabled products
        if product_data and product_data.get('disabled', False):
            return None  # Disabled products have no valid price
        
        # First try to parse from product's prices field
        if product_data and product_data.get('prices'):
            for price_line in product_data['prices']:
                # Cart prices - FIXED: Handle both "1pc" and "1 pc" formats
                if unit_key == '1pc' and (re.search(r'1\s*pc', price_line) or '1 for' in price_line):
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == '2pc' and (re.search(r'2\s*pc', price_line) or '2 for' in price_line):
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == '3pc' and (re.search(r'3\s*pc', price_line) or '3 for' in price_line):
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == '4pc' and (re.search(r'4\s*pc', price_line) or '4 for' in price_line):
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == '5pc' and (re.search(r'5\s*pc', price_line) or '5 for' in price_line):
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == '10pc' and (re.search(r'10\s*pc', price_line) or '10 for' in price_line):
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                # Flower prices  
                elif unit_key == '8th' and '🎱' in price_line:
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == '7th' and '🪙' in price_line:
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == 'half' and '🥝' in price_line:
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == 'oz' and '🧅' in price_line and '🧅🧅' not in price_line:
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == '2oz' and '🧅🧅' in price_line:
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == 'qp' and '🍔' in price_line:
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                # Syrup prices
                elif unit_key == '1l' and ('1l' in price_line or '1 line' in price_line):
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == '2l' and ('2l' in price_line or '2 line' in price_line):
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == '4l' and ('4l' in price_line or '4 line' in price_line):
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == '8l' and ('8l' in price_line or '8 line' in price_line):
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == 'pint' and 'pint' in price_line.lower():
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                # Pill prices
                elif unit_key == '1' and ('1 pill' in price_line and '2 pill' not in price_line):
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == '2' and '2 pill' in price_line:
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == '4' and '4 pill' in price_line:
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
                elif unit_key == '5' and '5 pill' in price_line:
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
        
        # Fallback to category-based defaults
        if category == '🖊️ Carts':
            fallback_map = {'1pc': 40, '2pc': 45, '3pc': 50, '4pc': 55, '5pc': 60, '10pc': 120}
            return fallback_map.get(unit_key, 40)
        elif category == '🌿 Flower':
            fallback_map = {'8th': 35, '7th': 50, 'half': 80, 'oz': 160, '2oz': 230, 'qp': 415}
            return fallback_map.get(unit_key, 80)
        elif category == '🍄 Shrooms':
            fallback_map = {'8th': 40, 'half': 90, 'oz': 180, '2oz': 280, 'qp': 500}
            return fallback_map.get(unit_key, 40)
        elif category == '🧪 Syrup':
            # Determine syrup preset (green/purple) from product data
            preset_key = 'green'  # Default to green (cheaper) preset
            if product_data:
                # Check for explicit preset in product data
                if product_data.get('syrup_preset'):
                    preset_key = product_data['syrup_preset']
                # Check product name for indicators
                elif product_data.get('name'):
                    name_lower = product_data['name'].lower()
                    if 'purple' in name_lower or 'lean' in name_lower or 'codeine' in name_lower:
                        preset_key = 'purple'
                    elif 'green' in name_lower or 'mgp' in name_lower:
                        preset_key = 'green'
            
            # Use database pricing for syrup with determined preset
            pricing_templates = get_pricing_templates()
            syrup_prices = pricing_templates['syrup'].get(preset_key, {})
            
            # Map combo quantity keys to preset keys
            quantity_map = {
                '1l': '1line',    # 1 line
                '2l': '2line',    # 2 lines  
                '4l': '4lines',   # 4 lines
                '8l': '8lines',   # 8 lines
                'pint': 'pint'    # Pint
            }
            
            preset_qty_key = quantity_map.get(unit_key)
            if preset_qty_key and preset_qty_key in syrup_prices:
                return syrup_prices[preset_qty_key]
            else:
                # Default to 1 line price if quantity not found
                return syrup_prices.get('1line', 35)
        elif category == '💊 Pills':
            # Use database pricing for pill fallback - default to 3 star
            pricing_templates = get_pricing_templates()
            pill_prices = pricing_templates['pills'].get('3', {})
            
            # Ensure unit_key is a string for proper lookup
            unit_key_str = str(unit_key)
            
            # Handle standard quantities
            if unit_key_str in pill_prices:
                return pill_prices[unit_key_str]
            elif unit_key_str == '3':
                # Calculate 3 pills as 1+2 combination
                return pill_prices.get('1', 15) + pill_prices.get('2', 25)
            elif unit_key_str == 'bulk':
                # Calculate bulk as 5 pills * 4 with bulk discount
                return pill_prices.get('5', 45) * 4
            else:
                return pill_prices.get('1', 15)  # Default to 1 pill price
        
        # Final fallback
        return 50.0
        
    except Exception as e:
        print(f"❌ Error in canonical pricing for {unit_key}: {e}")
        return 50.0

def build_product_price_map(products_data):
    """Build comprehensive price mapping using canonical pricing"""
    product_prices = {}
    
    for category, items in products_data.items():
        for item in items:
            product_name = item['original_name']
            
            # All possible units for this product
            possible_units = ['1pc', '2pc', '3pc', '4pc', '5pc', '10pc', '8th', '7th', 'half', 'oz', '2oz']
            
            for unit in possible_units:
                price = get_canonical_price(item, unit, category)
                if price and price > 0:
                    key = f"{product_name} ({unit})"
                    product_prices[key] = price
    
    return product_prices

def get_canonical_price_from_qty_data(product_data, qty_data, category):
    """
    Parse quantity callback data and return canonical price
    qty_data format: 'amount_productname_category_index' (e.g., '8th_White_Cherry_Gelato_🌿 Flower_0')
    """
    try:
        # Parse the quantity data
        parts = qty_data.split("_")
        if len(parts) >= 1:
            quantity_type = parts[0]  # e.g., "8th", "half", "1pc", etc.
            return get_canonical_price(product_data, quantity_type, category)
        else:
            return 50  # Fallback price
    except:
        return 50  # Fallback price

async def safe_edit_or_replace_message(query, text, reply_markup=None, parse_mode=None):
    """
    Helper function to handle editing messages that might contain media.
    If the message has media, it deletes and sends a new message with media preserved.
    If the message is text-only, it edits normally.
    """
    try:
        # Try to edit the message text normally first
        await query.edit_message_text(
            text=text,
            reply_markup=reply_markup,
            parse_mode=parse_mode
        )
        print("✅ Message edited successfully")
    except Exception as e:
        # If editing fails (likely due to media message), delete and send new WITH MEDIA
        if "no text in the message to edit" in str(e).lower():
            print("🔄 Media message detected - deleting and sending new message with media preserved")
            try:
                await query.delete_message()
                
                # Try to send with media first (preserve the media experience)
                global menu_media, menu_image_url
                media_sent = False
                
                # Try new file upload system first
                if menu_media:
                    try:
                        file_id = menu_media['file_id']
                        media_type = menu_media['type']
                        
                        if media_type == "photo":
                            await query.message.reply_photo(
                                photo=file_id,
                                caption=text,
                                reply_markup=reply_markup,
                                parse_mode=parse_mode
                            )
                        elif media_type == "animation":
                            await query.message.reply_animation(
                                animation=file_id,
                                caption=text,
                                reply_markup=reply_markup,
                                parse_mode=parse_mode
                            )
                        elif media_type == "video":
                            await query.message.reply_video(
                                video=file_id,
                                caption=text,
                                reply_markup=reply_markup,
                                parse_mode=parse_mode
                            )
                        media_sent = True
                        print("✅ New media message sent successfully")
                    except Exception as media_error:
                        print(f"⚠️ Failed to send with new media system: {media_error}")
                
                # Try legacy URL system if new system failed
                if not media_sent and menu_image_url:
                    try:
                        await query.message.reply_photo(
                            photo=menu_image_url,
                            caption=text,
                            reply_markup=reply_markup,
                            parse_mode=parse_mode
                        )
                        media_sent = True
                        print("✅ New media message sent via legacy URL system")
                    except Exception as url_error:
                        print(f"⚠️ Failed to send with legacy URL system: {url_error}")
                
                # Fallback to text-only if both media methods failed
                if not media_sent:
                    await query.message.reply_text(
                        text=text,
                        reply_markup=reply_markup,
                        parse_mode=parse_mode
                    )
                    print("✅ New text message sent as fallback")
                    
            except Exception as delete_error:
                print(f"❌ Failed to delete and replace message: {delete_error}")
                # Final fallback - try to answer the callback
                await query.answer("Please try again")
        else:
            print(f"❌ Unexpected error editing message: {e}")
            await query.answer("An error occurred, please try again")

# =================== Database-Only Product Management ===================
# Products are now loaded exclusively from database
# All database functions imported from bot/database.py for connection pooling optimization

# =================== Product Deletion System ===================

def cleanup_expired_deletion_sessions():
    """Clean up expired deletion sessions (older than 1 hour)"""
    current_time = datetime.now()
    expired_sessions = []
    
    for user_id, session in product_deletion_sessions.items():
        session_time = session.get('created_at', current_time)
        if isinstance(session_time, str):
            try:
                session_time = datetime.fromisoformat(session_time)
            except ValueError:
                session_time = current_time
        
        # Remove sessions older than 1 hour
        if (current_time - session_time).total_seconds() > 3600:
            expired_sessions.append(user_id)
    
    for user_id in expired_sessions:
        del product_deletion_sessions[user_id]
        print(f"🧹 Cleaned up expired deletion session for user {user_id}")

def remove_products_from_catalog(category, product_indices):
    """Safely remove products from database with atomic operations and proper backup"""
    import tempfile
    import shutil
    
    try:
        # Clean up expired sessions first
        cleanup_expired_deletion_sessions()
        
        # Use database helper function
        success, message = remove_products_from_database(category, product_indices)
        
        if not success:
            print(f"❌ {message}")
            return False, message
        
        # Create timestamped backup file
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_filename = f"bot_data_backup_delete_{timestamp}.json"
        
        try:
            # Create deep copy backup of complete state
            products_data = load_products_from_database()
            backup_data = {
                'products_database': copy.deepcopy(products_data),
                'timestamp': timestamp,
                'operation': 'product_deletion',
                'category': category,
                'indices': product_indices
            }
            
            # Save backup to temp file first, then rename (atomic)
            with tempfile.NamedTemporaryFile(mode='w', delete=False, suffix='.json') as temp_file:
                json.dump(backup_data, temp_file, indent=2)
                temp_filename = temp_file.name
            
            # Atomic rename
            shutil.move(temp_filename, backup_filename)
            print(f"💾 Created backup: {backup_filename}")
            
        except Exception as backup_error:
            print(f"⚠️ Backup creation failed: {backup_error}")
            return False, f"Backup creation failed: {str(backup_error)}"
        
        # Database operation already completed, just report success
        print(f"✅ {message}")
        return True, message
        
    except Exception as e:
        print(f"❌ Error deleting products: {e}")
        return False, f"Error deleting products: {str(e)}"

async def refresh_deletion_category_view(query, user_id, category):
    """Helper function to refresh the product deletion category view"""
    try:
        if user_id not in product_deletion_sessions:
            await query.answer("❌ Session expired. Please start again.")
            return
        
        products_data = load_products_from_database()
        if not products_data or category not in products_data:
            await query.answer("❌ Category not found.")
            return
        
        session = product_deletion_sessions[user_id]
        selected_products = session.get('selected_products', {})
        products_list = products_data[category]
        
        if not products_list:
            await query.answer("❌ No products in this category.")
            return
        
        # Build product selection buttons
        product_buttons = []
        selected_count = 0
        
        for idx, product in enumerate(products_list):
            product_key = f"{category}_{idx}"
            is_selected = product_key in selected_products
            if is_selected:
                selected_count += 1
            
            # Create checkbox-style button
            checkbox = "☑️" if is_selected else "☐"
            name = product.get('name', 'Unknown Product')
            grade = product.get('grade', 'No rating')
            visible = "🔒" if not product.get('visible', True) else "👁️"
            
            button_text = f"{checkbox} {name} ({grade}) {visible}"
            callback_data = f"delete_toggle_product_{category}_{idx}"
            
            product_buttons.append([InlineKeyboardButton(button_text, callback_data=callback_data)])
        
        # Add action buttons
        action_buttons = [
            [InlineKeyboardButton(f"☑️ Select All ({len(products_list)})", callback_data=f"delete_select_all_{category}")],
            [InlineKeyboardButton("🗑️ Confirm Deletion", callback_data=f"delete_confirm_{category}")],
            [InlineKeyboardButton("❌ Cancel", callback_data="delete_cancel")]
        ]
        
        product_buttons.extend(action_buttons)
        
        # Update session
        session['current_category'] = category
        session['step'] = 'product_selection'
        
        await query.edit_message_text(
            f"🗑️ **DELETE FROM {category}**\n\n"
            f"Select products to delete:\n\n"
            f"📦 **Available:** {len(products_list)} products\n"
            f"☑️ **Selected:** {selected_count} products\n\n"
            f"⚠️ **Warning:** Deletion cannot be undone!\n"
            f"⚠️ **Limit:** Do not delete more than 2 items at a time",
            reply_markup=InlineKeyboardMarkup(product_buttons),
            parse_mode="Markdown"
        )
        
    except Exception as e:
        print(f"❌ Error refreshing deletion view: {e}")
        await query.answer("❌ Error refreshing view. Please try again.")

def get_product_deletion_summary(category, product_indices):
    """Get a summary of products to be deleted for confirmation"""
    try:
        if category not in fallback_products:
            return None
        
        products_list = fallback_products[category]
        deletion_summary = []
        
        for index in product_indices:
            if 0 <= index < len(products_list):
                product = products_list[index]
                name = product.get('name', 'Unknown')
                grade = product.get('grade', 'No rating')
                visible = "🔒 Hidden" if not product.get('visible', True) else "👁️ Visible"
                deletion_summary.append({
                    'name': name,
                    'grade': grade,
                    'visible': visible,
                    'index': index
                })
        
        return deletion_summary
        
    except Exception as e:
        print(f"❌ Error getting deletion summary: {e}")
        return None

async def check_star_tier_eligibility(query, user_id, session):
    """Check if user meets star tier requirements for selected combo size"""
    # Validate session data structure to prevent KeyError: 'data'
    if not isinstance(session, dict):
        print(f"❌ Invalid session type for user {user_id}: {type(session)}")
        await query.answer("❌ Session error. Please restart your combo selection.", show_alert=True)
        return
    
    # Check if this is a combo session (has required keys)
    if "combo_size" not in session or "discount_amount" not in session:
        print(f"❌ Invalid combo session for user {user_id}. Keys: {list(session.keys())}")
        await query.answer("❌ Invalid combo session. Please restart your combo selection.", show_alert=True)
        # Clean up invalid session
        if user_id in interactive_combo_sessions:
            del interactive_combo_sessions[user_id]
        return
    
    combo_size = session["combo_size"]
    discount_amount = session["discount_amount"]
    
    # Get user's purchase count
    user_purchases = user_purchase_count.get(user_id, 0)
    
    # Determine required star tier based on combo size
    required_tier = 0  # Default for 2-item combo
    if combo_size == 3:
        required_tier = 1  # Need 1+ purchases
    elif combo_size == 4:
        required_tier = 3  # Need 3+ purchases
    
    # Check eligibility
    if user_purchases >= required_tier:
        # User is eligible - proceed to product selection
        await start_product_selection(query, user_id, session)
    else:
        # User doesn't meet requirements
        star_display = "⭐" * required_tier if required_tier > 0 else "New Customer"
        user_star_display = "⭐" * user_purchases if user_purchases > 0 else "New Customer"
        
        # Show eligibility message
        eligibility_buttons = [
            [InlineKeyboardButton("🎯 Try 2-Item Combo", callback_data="combo_size_2")],
            [InlineKeyboardButton("🔙 Back to Size Selection", callback_data="category_🎮 Create Combo")],
            [InlineKeyboardButton("🛍️ Browse Products", callback_data="browse_products")]
        ]
        
        await query.edit_message_text(
            f"🎮 **{combo_size}-Item Combo Requirements**\n\n"
            f"❌ **Not eligible yet!**\n\n"
            f"🌟 **Your tier:** {user_star_display} ({user_purchases} completed orders)\n"
            f"🎯 **Required:** {star_display} ({required_tier}+ completed orders)\n\n"
            f"💡 **Complete more orders to unlock bigger combos!**\n\n"
            f"🎉 **Good news:** 2-Item Combos are available to everyone!",
            reply_markup=InlineKeyboardMarkup(eligibility_buttons),
            parse_mode="Markdown"
        )

async def start_product_selection(query, user_id, session):
    """Start product selection flow for approved combo"""
    # Initialize session tracking for product selection
    session["step"] = "select_products"
    session["selected_products"] = []
    session["current_product_index"] = 0
    
    # Get products data
    products_data = get_products_for_user(user_id)
    
    # Start with first category selection
    await show_category_products_for_combo(query, user_id, session, products_data)

async def show_category_products_for_combo(query, user_id, session, products_data):
    """Show products from the current category for combo selection"""
    # Validate session data structure
    if not isinstance(session, dict) or "combo_size" not in session or "selected_categories" not in session:
        print(f"❌ Invalid combo session in show_category_products_for_combo for user {user_id}. Keys: {list(session.keys()) if isinstance(session, dict) else 'not dict'}")
        await query.answer("❌ Session error. Please restart your combo selection.", show_alert=True)
        return
    
    current_index = session.get("current_product_index", 0)
    combo_size = session["combo_size"]
    selected_categories = session["selected_categories"]
    
    # Safety check
    if current_index >= len(selected_categories):
        await finalize_combo_selection(query, user_id, session)
        return
    
    current_category = selected_categories[current_index]
    
    # Get products for current category
    category_products = products_data.get(current_category, [])
    
    if not category_products:
        # Skip to next category if no products
        session["current_product_index"] += 1
        await show_category_products_for_combo(query, user_id, session, products_data)
        return
    
    # Create product selection buttons
    product_buttons = []
    for index, product in enumerate(category_products[:10]):  # Limit to 10 products
        product_name = product.get("original_name", product.get("name", "Unknown"))
        grade = product.get("grade", "")
        price_info = ""
        
        # Get first price for display
        if product.get("prices"):
            first_price = product["prices"][0]
            price_match = re.search(r'\$([0-9,]+)', first_price)
            if price_match:
                price_info = f" - from ${price_match.group(1)}"
        
        button_text = f"{product_name}{price_info}"
        if len(button_text) > 60:
            button_text = button_text[:57] + "..."
            
        product_buttons.append([InlineKeyboardButton(
            button_text,
            callback_data=f"combo_product_{current_category}_{index}"
        )])
    
    # Add navigation buttons
    product_buttons.append([InlineKeyboardButton("🔙 Back to Categories", callback_data="category_🎮 Create Combo")])
    
    # Show progress and selected items so far
    progress_text = ""
    if session.get("selected_products"):
        progress_text = "\n📦 **Selected so far:**\n"
        for i, selected in enumerate(session["selected_products"]):
            progress_text += f"└ Item {i+1}: {selected['name']}\n"
        progress_text += "\n"
    
    await query.edit_message_text(
        f"🎮 **{combo_size}-Item Combo Builder**\n\n"
        f"🎯 **Step 3:** Select Product {current_index + 1}/{combo_size}\n"
        f"📂 **Category:** {current_category}\n\n"
        f"{progress_text}"
        f"Choose a product from {current_category}:\n\n"
        f"💰 **Your savings: ${session['discount_amount']} off!**",
        reply_markup=InlineKeyboardMarkup(product_buttons),
        parse_mode="Markdown"
    )

async def finalize_combo_selection(query, user_id, session):
    """Show final combo summary and add to cart with proper discount"""
    # Validate session data structure
    if not isinstance(session, dict) or "combo_size" not in session or "discount_amount" not in session:
        print(f"❌ Invalid combo session in finalize_combo_selection for user {user_id}. Keys: {list(session.keys()) if isinstance(session, dict) else 'not dict'}")
        await query.answer("❌ Session error. Please restart your combo selection.", show_alert=True)
        return
        
    selected_products = session.get("selected_products", [])
    combo_size = session["combo_size"]
    discount_amount = session["discount_amount"]
    
    if len(selected_products) != combo_size:
        await query.answer("❌ Combo incomplete. Please try again.", show_alert=True)
        return
    
    # Calculate total regular price
    total_regular = 0
    for product in selected_products:
        price = get_canonical_price(product["product_data"], product["quantity_type"], product["category"])
        if price:
            total_regular += price
        else:
            total_regular += 50  # Fallback price
    
    # Apply discount
    combo_price = max(1, int(total_regular - discount_amount))
    savings = total_regular - combo_price
    
    # Build combo summary
    combo_summary = f"🎮 **Combo Summary**\n\n"
    combo_summary += f"📦 **Your {combo_size}-Item Combo:**\n"
    for i, product in enumerate(selected_products):
        combo_summary += f"├ {product['name']} ({product['quantity_display']})\n"
    combo_summary += f"\n💰 **Pricing:**\n"
    combo_summary += f"├ Regular Total: ~~${total_regular}~~\n"
    combo_summary += f"├ Combo Price: **${combo_price}**\n"
    combo_summary += f"└ **You Save: ${savings}! (${discount_amount} off)**\n\n"
    combo_summary += f"Ready to add this combo to your cart?"
    
    buttons = [
        [InlineKeyboardButton(f"🛒 Add Combo to Cart - ${combo_price}", callback_data="finalize_size_based_combo")],
        [InlineKeyboardButton("🔙 Back to Products", callback_data="combo_back_to_products")],
        [InlineKeyboardButton("❌ Cancel Combo", callback_data="category_🎮 Create Combo")]
    ]
    
    await query.edit_message_text(
        combo_summary,
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="Markdown"
    )

def cleanup_duplicate_categories():
    """Clean up all duplicate categories using comprehensive normalization and remove duplicate products"""
    # Load current products from database
    products_data = load_products_from_database()
    if not products_data:
        print("🧹 No products to clean up")
        return
    
    # Create a snapshot of current categories to avoid modifying dict during iteration
    current_categories = list(products_data.keys())
    consolidated_products = {}
    
    # Process each existing category
    for old_category in current_categories:
        canonical_category = normalize_category(old_category)
        
        # Initialize the canonical category if it doesn't exist
        if canonical_category not in consolidated_products:
            consolidated_products[canonical_category] = []
        
        # Move all products from old category to canonical category
        if old_category in products_data:
            consolidated_products[canonical_category].extend(products_data[old_category])
    
    # Remove duplicate products within each category
    for category, products_list in consolidated_products.items():
        unique_products = []
        seen_names = set()
        
        for product in products_list:
            product_name = product.get('name', '') or product.get('original_name', '')
            if product_name and product_name not in seen_names:
                unique_products.append(product)
                seen_names.add(product_name)
        
        consolidated_products[category] = unique_products
    
    # Save the consolidated version to database
    save_products_to_database(consolidated_products)
    
    # Count products after cleanup
    total_products = sum(len(products) for products in consolidated_products.values())
    print(f"🧹 Cleaned up categories and duplicates. Categories: {list(consolidated_products.keys())}, Total products: {total_products}")

# =================== In-Memory Storage ===================
user_regions = {}
user_cart = {}
user_orders = {}
user_purchase_count = {}
user_reup_settings = {}  # Format: {user_id: {'mute_days': 3, 'mute_until': datetime}}
user_notification_mutes = {}  # Format: {user_id: datetime_when_mute_ends}
user_addresses = {}  # Format: {user_id: [{'name': 'Home', 'address': '123 Main St'}, {'name': 'Work', 'address': '456 Office Blvd'}]}
address_input_state = {}  # Format: {user_id: {'step': 'name'/'address', 'editing_index': 0, 'temp_data': {}}}
order_address_state = {}  # Format: {user_id: {'address_name': 'Home', 'address_text': '123 Main St'}}
product_edit_state = {}  # Format: {user_id: {'category': '🌿 Flower', 'product_index': 0, 'field': 'prices', 'price_index': 2, 'temp_data': {...}}}
alert_cooldowns = {}  # Prevent duplicate admin alerts - Format: {callback_data: datetime}
custom_alert_state = {}  # Store custom alert region info for admin messages
admin_custom_notification_state = {}  # Format: {user_id: {'step': 'waiting_custom_message', 'message': 'text', 'selected_regions': set()}}
admin_custom_minimum_state = {}  # Format: {user_id: True} - tracks admins entering custom minimum amount

# =================== Database Caching System ===================
# Cache for product data to reduce repeated database calls
products_cache = {'data': None, 'timestamp': None, 'ttl': 300}  # 5-minute TTL

# =================== Database Function Wrappers ===================
# Wrappers to call bot/database.py functions with proper parameters

def invalidate_products_cache():
    """Invalidate the products cache to force fresh database load"""
    products_cache['data'] = None
    products_cache['timestamp'] = None
    print("🔄 Products cache invalidated")

def load_products_from_database():
    """Load products from database - wrapper for bot/database version"""
    return db.load_products_from_database(products_cache)

def get_products_for_user(user_id=None):
    """Get products for user - wrapper for bot/database version"""
    return db.get_products_for_user(user_id, hidden_unlocked, ADMIN_USER_IDS, combo_templates, products_cache)

def get_products_database():
    """Get products from database for editing - wrapper for bot/database version"""
    return db.get_products_database(products_cache)

def save_products_to_database(products_data):
    """Save products to database - wrapper for bot/database version"""
    return db.save_products_to_database(products_data, invalidate_products_cache)

def add_product_to_database(category, product_data):
    """Add product to database - wrapper for bot/database version"""
    return db.add_product_to_database(category, product_data, products_cache, invalidate_products_cache)

def update_product_in_database(category, product_index, updates):
    """Update product in database - wrapper for bot/database version"""
    return db.update_product_in_database(category, product_index, updates, products_cache, invalidate_products_cache)

def remove_products_from_database(category, product_indices):
    """Remove products from database - wrapper for bot/database version"""
    return db.remove_products_from_database(category, product_indices, products_cache, invalidate_products_cache)

# =================== Bundle Discount System ===================
# Removed bundle system - only using combo deals now

# =================== Fire Sale System ===================
is_sale_active = False
original_prices_backup = {}
sale_end_job = None

# =================== Shop Status System ===================
is_shop_open = True  # Default shop is open

# =================== Minimum Order System ===================
minimum_order_amount = 30.0  # Default minimum order amount in dollars (fallback only)

# =================== Dynamic Distance-Based Minimum System ===================
allow_conditional_orders = True  # Allow orders below minimum with warning (soft block)
distance_tiers = {
    '0-14': 20,      # Under 15 min drive = $20 minimum
    '15-25': 30,     # 15-25 min drive = $30 minimum
    '26-35': 45,     # 26-35 min drive = $45 minimum
    '36-45': 65,     # 36-45 min drive = $65 minimum
    '46+': 100       # 46+ min drive = $100 minimum
}

# =================== Menu Aesthetics System ===================
menu_image_url = None  # Customizable main menu image/GIF URL (legacy fallback)
menu_media = None  # New file upload system: {'type': 'photo'|'animation'|'video', 'file_id': str, 'updated_by': int, 'updated_at': str}

# =================== Message Board System ===================
daily_announcements = {}  # Format: {'message': 'text', 'date': 'YYYY-MM-DD', 'enabled': True}

# =================== Shop Gate System ===================
shop_unlocked = False  # When True, users can join without referral codes
gate_message = ""  # Custom message shown when gate is unlocked (e.g., "Use code 1234567 this weekend")
verification_screen_message = ""  # Custom verification screen text (locked gate mode)

# =================== Payment Methods System ===================
payment_methods = {
    'apple_pay_number': '',
    'zelle_number': '',
    'cashapp_cashtag': '',
    'cashapp_link': '',
    'payment_description': 'Orders $45 and lower put beats, $50 and up put 🎧studio time🎤'
}
payment_edit_state = {}  # Format: {user_id: {'field': 'apple_pay_number'|'zelle_number'|'cashapp_cashtag'|'cashapp_link'|'payment_description'}}

# Customizable fire sale discounts
fire_sale_discounts = {
    'eighths_quarters': 5,     # 🎱🪙 Eighths & Quarters
    'halfs': 7,                # 🥝 Halfs  
    'ounces': 17,              # 🧅 Ounces
    'two_ounces': 20,          # 🧅🧅 2 Ounces
    'qps_hps': 37,             # QPs & HPs
    'syrup': 15,               # 🧪 Syrup
    'pills': 8,                # 💊 Pills
    'carts_others': 5          # 🖊️ Carts & Others
}

# Helper function to check if user notifications are muted
def is_user_muted(user_id):
    """Check if user's reup notifications are currently muted"""
    if user_id not in user_notification_mutes:
        return False
    
    mute_until = user_notification_mutes[user_id]
    if datetime.now() >= mute_until:
        # Mute period expired, remove from muted list
        del user_notification_mutes[user_id]
        return False
    
    return True
    
    # Reconstruct the full formatted message with order data
    try:
        # Get customer info (fix schema mismatch: use user_name instead of customer_name)
        customer_user = order_found.get('user_name', f'User {customer_user_id}')
        customer_region = order_found.get('region', user_regions.get(int(customer_user_id), 'Unknown'))
        
        # Extract address info (fix schema mismatch: use correct field names)
        delivery_address = order_found.get('delivery_address', {})
        if isinstance(delivery_address, dict):
            address_name = delivery_address.get('name', 'Address')
            address_text = delivery_address.get('address', '')
        else:
            # Fallback parsing from message
            address_match = re.search(r'🏠 \*\*Delivery Address:\*\* ([^\n]+)', message_text)
            copy_match = re.search(r'📋 \*\*Copy Address:\*\* (.+)', message_text)
            address_name = address_match.group(1).strip() if address_match else 'Address'
            address_text = copy_match.group(1).strip().replace('`', '') if copy_match else 'Unknown Address'
        
        # Ensure consistent int handling for user IDs
        user_id_int = int(customer_user_id)
        
        # Escape markdown in customer name and address safely
        escaped_customer_user = escape_markdown(customer_user)
        escaped_address_name = escape_markdown(address_name)  
        escaped_address_text = address_text.replace('`', '')  # Remove existing backticks, we'll add our own
        
        # Check if this is a meetup order (use delivery_mode flag if available, fallback to heuristics)
        delivery_mode = order_found.get('delivery_mode', 'delivery')
        is_meetup_order = (delivery_mode == 'meetup') or ('meetup' in address_text.lower()) or (address_name == 'Meetup Delivery')
        
        # Reconstruct the formatted message with meetup detection
        if is_meetup_order:
            reconstructed = (
                f"🚗 **MEETUP ORDER RECEIVED** 🚗\n\n"
                f"📦 **Order ID:** {order_id}\n"
                f"👤 **Customer:** [{escaped_customer_user}](tg://user?id={user_id_int})\n"
                f"📍 **Region:** {customer_region}\n"
                f"🤝 **Delivery Type:** Meetup Coordination Required\n"
                f"💬 **Next Step:** DM customer to coordinate meetup location\n\n"
            )
        else:
            reconstructed = (
                f"🔔 **NEW ORDER RECEIVED** 🔔\n\n"
                f"📦 **Order ID:** {order_id}\n"
                f"👤 **Customer:** [{escaped_customer_user}](tg://user?id={user_id_int})\n"
                f"📍 **Region:** {customer_region}\n"
                f"🏠 **Delivery Address:** {escaped_address_name}\n"
                f"📋 **Copy Address:** `{escaped_address_text}`\n\n"
            )
        
        # Extract items section
        items_match = re.search(r'🛒 \*\*Items:\*\*\n(.*?)\n\n💰', message_text, re.DOTALL)
        if items_match:
            items_section = items_match.group(1).strip()
            reconstructed += f"🛒 **Items:**\n{items_section}\n\n"
        else:
            reconstructed += "🛒 **Items:**\n• Order items\n\n"
        
        # Extract total and timestamp
        total_match = re.search(r'💰 \*\*Total:\*\* (.+)', message_text)
        time_match = re.search(r'⏰ \*\*Time:\*\* (.+)', message_text)
        
        if total_match:
            reconstructed += f"💰 **Total:** {total_match.group(1)}\n"
        
        if time_match:
            reconstructed += f"⏰ **Time:** {time_match.group(1)}"
        
        return reconstructed
        
    except Exception as e:
        print(f"⚠️ Error reconstructing formatted message: {e}")
        # Fallback - at minimum fix address formatting
        formatted_message = message_text
        address_match = re.search(r'📋 \*\*Copy Address:\*\* (.+)', message_text)
        if address_match:
            address_text = address_match.group(1).strip().replace('`', '')
            escaped_address_text = escape_markdown(address_text)
            formatted_message = message_text.replace(
                f'📋 **Copy Address:** {address_text}',
                f'📋 **Copy Address:** `{escaped_address_text}`'
            )
        return formatted_message


# =================== Fire Sale System Functions ===================
def get_discount_amount(price_line):
    """Determine discount amount based on product type using customizable values"""
    price_line_lower = price_line.lower()
    
    # Eighths and quarters
    if "🎱" in price_line or "8th" in price_line_lower:
        return fire_sale_discounts['eighths_quarters']
    elif "🪙" in price_line or ("quarter" in price_line_lower and "pound" not in price_line_lower):
        return fire_sale_discounts['eighths_quarters']
    
    # Halfs
    elif "🥝" in price_line or ("half" in price_line_lower and "pound" not in price_line_lower):
        return fire_sale_discounts['halfs']
    
    # Ounces
    elif "🧅" in price_line and "🧅🧅" not in price_line or ("ounce" in price_line_lower and "2" not in price_line_lower):
        return fire_sale_discounts['ounces']
    
    # 2 ounces
    elif "🧅🧅" in price_line or "2 ounce" in price_line_lower:
        return fire_sale_discounts['two_ounces']
    
    # Quarter pounds (QPs)
    elif "qp" in price_line_lower or ("quarter" in price_line_lower and "pound" in price_line_lower):
        return fire_sale_discounts['qps_hps']
    
    # Half pounds (HPs)
    elif "hp" in price_line_lower or ("half" in price_line_lower and "pound" in price_line_lower):
        return fire_sale_discounts['qps_hps']
    
    # Carts and other products
    else:
        return fire_sale_discounts['carts_others']

def apply_fire_sale_discounts():
    """Apply fire sale discounts to all products"""
    global is_sale_active, original_prices_backup
    
    if is_sale_active:
        return False  # Sale already active
    
    # Fire sale now applies to fallback products in real-time during display
    # No backup needed for fallback products
    
    is_sale_active = True
    print(f"🔥 FIRE SALE ACTIVATED! Discounts now apply to all fallback products")
    return True

def restore_original_prices():
    """Restore original prices after fire sale ends"""
    global is_sale_active, original_prices_backup, sale_end_job
    
    if not is_sale_active:
        return False
    
    # Fire sale discounts are applied dynamically, no need to restore prices
    
    # Clear sale state
    is_sale_active = False
    original_prices_backup = {}
    if sale_end_job:
        sale_end_job = None
    
    fallback_data = get_fallback_products_with_combos()
    total_products = sum(len(products_list) for products_list in fallback_data.values())
    print(f"💰 FIRE SALE ENDED! Original prices restored for {total_products} products")
    return True

async def send_fire_sale_notification(context, duration_hours=None):
    """Send fire sale notification to users who aren't on cooldown and have fire sale alerts enabled"""
    notification_count = 0
    cooldown_skipped = 0
    toggle_disabled_skipped = 0
    
    fire_message = (
        f"🔥🔥🔥 **FIRE SALE ACTIVATED!** 🔥🔥🔥\n\n"
        f"💥 **MASSIVE DISCOUNTS ON ALL PRODUCTS!**\n"
        f"🎱 **Eighths & Quarters:** ${fire_sale_discounts['eighths_quarters']} OFF\n"
        f"🥝 **Halfs:** ${fire_sale_discounts['halfs']} OFF\n"
        f"🧅 **Ounces:** ${fire_sale_discounts['ounces']} OFF\n"
        f"🧅🧅 **2 Ounces:** ${fire_sale_discounts['two_ounces']} OFF\n"
        f"🏋️ **QPs & HPs:** ${fire_sale_discounts['qps_hps']} OFF\n\n"
        f"⚡ **LIMITED TIME ONLY!**\n"
        f"{'🕐 Sale ends at 2 AM EST!' if not duration_hours else f'🕐 Sale ends in {duration_hours} hours!'}\n\n"
        f"🛒 **Check /menu NOW for discounted prices!**\n\n"
        f"🔥 Don't miss out - prices this low won't last! 🔥"
    )
    
    # Send to users who aren't on cooldown and have fire sale alerts enabled
    for user_id in user_regions.keys():
        # Check if user has fire sale alerts toggled OFF
        user_settings = user_reup_settings.get(user_id, {})
        fire_sale_alerts_enabled = user_settings.get('fire_sale_alerts', True)  # Default ON
        
        if not fire_sale_alerts_enabled:
            toggle_disabled_skipped += 1
            print(f"🔕 Skipping fire sale alert to user {user_id} - fire sale alerts disabled")
            continue
        
        # Skip users who are on cooldown (just confirmed an order)
        if is_user_muted(user_id):
            cooldown_skipped += 1
            print(f"⏸️ Skipping fire sale alert to user {user_id} - on cooldown after recent order")
            continue
        
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=fire_message,
                parse_mode="Markdown"
            )
            notification_count += 1
        except Exception as e:
            print(f"⚠️ Failed to send fire sale notification to user {user_id}: {e}")
    
    print(f"🔥 FIRE SALE notification sent to {notification_count} users")
    print(f"⏸️ Skipped {cooldown_skipped} users on cooldown (no need to tease them with sales they can't use!)")
    print(f"🔕 Skipped {toggle_disabled_skipped} users with fire sale alerts disabled")
    return notification_count

# =================== Enhanced Notification System Functions ===================

async def send_admin_notification(context, notification_type, user_info, **kwargs):
    """Centralized function to send notifications to all admin users"""
    try:
        # Ensure we have valid context
        if not context or not hasattr(context, 'bot'):
            print("⚠️ Invalid context for admin notification")
            return False
        
        # Format the notification message based on type
        if notification_type == "user_verified":
            # Extract user details
            user_id = user_info.get('user_id')
            first_name = user_info.get('first_name', 'Unknown')
            last_name = user_info.get('last_name', '')
            username = user_info.get('username', '')
            verification_code = user_info.get('verification_code', 'N/A')
            verification_method = user_info.get('verification_method', 'Unknown')
            referrer_name = user_info.get('referrer_name', 'Direct Admin Verification')
            join_date = user_info.get('join_date', datetime.now().strftime('%Y-%m-%d'))
            
            # Build user display name with clickable link
            display_name = f"{first_name} {last_name}".strip()
            if username:
                display_name += f" (@{username})"
            
            # Escape display name and make it clickable
            escaped_display_name = escape_markdown(display_name)
            clickable_user = f"[{escaped_display_name}](tg://user?id={user_id})"
            
            message = (
                f"🔔 **New User Verified**\n\n"
                f"👤 User: {clickable_user}\n"
                f"👥 Invited by: {referrer_name}\n"
                f"🔑 Code: {verification_code}\n"
                f"📅 Date: {join_date}\n"
                f"🎯 Method: {verification_method}"
            )
            
        elif notification_type == "reward_claimed":
            # Extract reward details
            user_id = user_info.get('user_id')
            first_name = user_info.get('first_name', 'Unknown')
            last_name = user_info.get('last_name', '')
            username = user_info.get('username', '')
            reward_type = kwargs.get('reward_type', 'Unknown')
            reward_source = kwargs.get('reward_source', 'N/A')
            claim_time = kwargs.get('claim_time', datetime.now().strftime('%Y-%m-%d %H:%M'))
            
            # Build user display name with clickable link
            display_name = f"{first_name} {last_name}".strip()
            if username:
                display_name += f" (@{username})"
            
            # Escape display name and make it clickable
            escaped_display_name = escape_markdown(display_name)
            clickable_user = f"[{escaped_display_name}](tg://user?id={user_id})"
                
            # Format reward type for display
            reward_display = reward_type.replace('_', ' ').title()
            
            message = (
                f"🎁 **Reward Claimed**\n\n"
                f"👤 User: {clickable_user}\n"
                f"🏆 Reward: {reward_display}\n"
                f"📅 Claimed: {claim_time}\n"
                f"🎯 Source: {reward_source}"
            )
            
        else:
            print(f"⚠️ Unknown admin notification type: {notification_type}")
            return False
        
        # Send notification to all admin users
        notification_count = 0
        for admin_id in ADMIN_USER_IDS:
            try:
                await context.bot.send_message(
                    chat_id=admin_id,
                    text=message,
                    parse_mode="Markdown"
                )
                notification_count += 1
            except Exception as e:
                print(f"⚠️ Failed to send admin notification to admin {admin_id}: {e}")
        
        print(f"📨 Admin notification sent to {notification_count} admins for {notification_type}")
        return True
        
    except Exception as e:
        print(f"❌ Failed to send admin notification ({notification_type}): {e}")
        return False

async def show_enhanced_region_selection(query, context, notification_type):
    """Show enhanced region selection with multiple options"""
    region_buttons = [
        [InlineKeyboardButton("🌐 ALL Regions", callback_data=f"send_notif_{notification_type}_all")],
        [InlineKeyboardButton("📍 Current Serving Region", callback_data=f"send_notif_{notification_type}_current")],
        [InlineKeyboardButton("🎯 Select Multiple Regions", callback_data=f"multi_select_{notification_type}")],
        [InlineKeyboardButton("─" * 30, callback_data="separator")]
    ]
    
    # Add individual regions
    for region in REGIONS.keys():
        user_count = len([uid for uid, reg in user_regions.items() if reg == region])
        muted_count = len([uid for uid, reg in user_regions.items() if reg == region and is_user_muted(uid)])
        active_count = user_count - muted_count
        region_buttons.append([InlineKeyboardButton(f"📍 {region} ({active_count} active)", callback_data=f"send_notif_{notification_type}_{region}")])
    
    region_buttons.append([InlineKeyboardButton("🔙 Back to Types", callback_data="admin_send_notification")])
    
    type_descriptions = {
        # Product updates notification type removed
        "location": "🚛 Location Updates - Driver location, delivery zones", 
        "sales": "🔥 Sales & Promotions - Discounts, special offers",
        "general": "📢 General Messages - Announcements, updates"
    }
    
    await query.edit_message_text(
        f"🎯 **{type_descriptions.get(notification_type, 'Notification')}**\n\n"
        f"📍 **Choose region target:**\n\n"
        f"🌐 Send to all regions at once\n"
        f"📍 Current serving region only ({bot.location.current_serving_region})\n"
        f"🎯 Select multiple regions manually\n"
        f"📍 Individual region selection\n\n"
        f"🔕 Muted users will be automatically skipped",
        reply_markup=InlineKeyboardMarkup(region_buttons),
        parse_mode="Markdown"
    )

async def send_enhanced_notification(query, context, notification_type, region_code):
    """Send enhanced notification based on type and region"""
    user_id = query.from_user.id
    
    # Determine target regions
    if region_code == "all":
        target_regions = list(REGIONS.keys())
        region_description = "ALL Regions"
    elif region_code == "current":
        target_regions = [bot.location.current_serving_region]
        region_description = f"Current Region ({bot.location.current_serving_region})"
    else:
        target_regions = [region_code]
        region_description = region_code
    
    # Get custom message if it's a custom notification
    custom_message = None
    if notification_type == "custom" and user_id in admin_custom_notification_state:
        custom_message = admin_custom_notification_state[user_id].get('custom_message')
    
    # Define default messages for each notification type
    messages = {
        # Products notification messages removed
        "location": [
            "🚛 **Mobile & heading your way!**\n\nWe're on the move - place your order now!",
            "📍 **Driver in your area!**\n\nWe're nearby and ready for orders - check /menu!",
            "🚗 **On the way! (30-45 min)**\n\nGet your orders ready - we'll be there soon!"
        ],
        "sales": [
            "🔥 **Special Promotion Active!**\n\nLimited time offers available - check /menu for deals!",
            "💰 **Sale Prices Now Live!**\n\nSave on select items - browse /menu for savings!",
            "🎉 **Flash Sale Alert!**\n\nDon't miss out - special prices available now!"
        ],
        "general": [
            "🚗 **Shop Heading Your Way!**\n\nWe're heading to deliver an order near your area - check /menu if you need anything!\n\n⚡ **Order now for faster ETA times and lower minimum order amounts.** If we're further out when you order, there's a chance we can't make it to you if your order doesn't hit the required minimum amount.",
            "📍 **Delivery Run Near You!**\n\nWe're making a delivery in your area - place orders now if needed!\n\n🎯 **Order while we're close for better delivery terms and faster service.** Waiting until we're further away means higher minimums and potential missed deliveries if quotas aren't met.",
            "🛍️ **Order Near Your Area!**\n\nWe're heading to deliver to someone nearby - don't miss out, check /menu!\n\n🚨 **Best time to order is NOW for faster delivery and lower minimums.** If you wait until we're further out, your order might not qualify if it doesn't meet the higher minimum requirements."
        ]
    }
    
    # Use custom message or select from predefined
    if custom_message:
        selected_message = custom_message
    else:
        type_messages = messages.get(notification_type, messages["general"])
        selected_message = random.choice(type_messages)
    
    # Send notifications
    notification_count = 0
    muted_count = 0
    
    for region in target_regions:
        for uid, reg in user_regions.items():
            if reg == region:
                if is_user_muted(uid):
                    muted_count += 1
                    continue
                
                try:
                    await context.bot.send_message(
                        chat_id=uid,
                        text=selected_message,
                        parse_mode="Markdown"
                    )
                    notification_count += 1
                except Exception as e:
                    print(f"⚠️ Failed to send notification to user {uid}: {e}")
    
    # Clean up custom notification state if used
    if notification_type == "custom" and user_id in admin_custom_notification_state:
        del admin_custom_notification_state[user_id]
    
    # Show success message
    await query.edit_message_text(
        f"✅ **Notification Sent Successfully!**\n\n"
        f"🎯 **Target:** {region_description}\n"
        f"📊 **Delivered to:** {notification_count} users\n"
        f"🔕 **Skipped (muted):** {muted_count} users\n\n"
        f"📝 **Message:**\n{selected_message[:150]}{'...' if len(selected_message) > 150 else ''}\n\n"
        f"All recipients should receive the notification shortly!",
        parse_mode="Markdown"
    )

async def update_multi_region_selection(query, context, user_id):
    """Update the multiple region selection interface"""
    if user_id not in admin_custom_notification_state:
        return
    
    selected_regions = admin_custom_notification_state[user_id].get('selected_regions', set())
    notification_type = admin_custom_notification_state[user_id].get('notification_type', 'general')
    
    region_buttons = []
    
    for region in REGIONS.keys():
        user_count = len([uid for uid, reg in user_regions.items() if reg == region])
        muted_count = len([uid for uid, reg in user_regions.items() if reg == region and is_user_muted(uid)])
        active_count = user_count - muted_count
        
        # Show checkmark if selected
        prefix = "✅" if region in selected_regions else "⬜"
        region_buttons.append([InlineKeyboardButton(f"{prefix} {region} ({active_count} active)", callback_data=f"multi_region_{region}")])
    
    # Add action buttons
    region_buttons.append([InlineKeyboardButton("─" * 30, callback_data="separator")])
    
    if selected_regions:
        region_buttons.append([InlineKeyboardButton(f"📢 Send to {len(selected_regions)} Selected Regions", callback_data=f"send_multi_notif_{notification_type}")])
    
    region_buttons.append([InlineKeyboardButton("🔙 Back to Types", callback_data="admin_send_notification")])
    
    selected_list = ", ".join(selected_regions) if selected_regions else "None selected"
    
    await query.edit_message_text(
        f"🎯 **Multiple Region Selection**\n\n"
        f"✅ **Selected:** {selected_list}\n\n"
        f"Click regions to toggle selection:\n"
        f"✅ = Selected\n"
        f"⬜ = Not selected\n\n"
        f"🔕 Muted users will be automatically skipped",
        reply_markup=InlineKeyboardMarkup(region_buttons),
        parse_mode="Markdown"
    )

async def send_multi_region_notification(query, context, notification_type, selected_regions):
    """Send notification to multiple selected regions"""
    user_id = query.from_user.id
    
    # Get custom message if it's a custom notification
    custom_message = None
    if notification_type == "custom" and user_id in admin_custom_notification_state:
        custom_message = admin_custom_notification_state[user_id].get('custom_message')
    
    # Define default messages for each notification type
    messages = {
        # Products notification messages removed
        "location": [
            "🚛 **Mobile & heading your way!**\n\nWe're on the move - place your order now!",
            "📍 **Driver in your area!**\n\nWe're nearby and ready for orders - check /menu!",
            "🚗 **On the way! (30-45 min)**\n\nGet your orders ready - we'll be there soon!"
        ],
        "sales": [
            "🔥 **Special Promotion Active!**\n\nLimited time offers available - check /menu for deals!",
            "💰 **Sale Prices Now Live!**\n\nSave on select items - browse /menu for savings!",
            "🎉 **Flash Sale Alert!**\n\nDon't miss out - special prices available now!"
        ],
        "general": [
            "🚗 **Shop Heading Your Way!**\n\nWe're heading to deliver an order near your area - check /menu if you need anything!\n\n⚡ **Order now for faster ETA times and lower minimum order amounts.** If we're further out when you order, there's a chance we can't make it to you if your order doesn't hit the required minimum amount.",
            "📍 **Delivery Run Near You!**\n\nWe're making a delivery in your area - place orders now if needed!\n\n🎯 **Order while we're close for better delivery terms and faster service.** Waiting until we're further away means higher minimums and potential missed deliveries if quotas aren't met.",
            "🛍️ **Order Near Your Area!**\n\nWe're heading to deliver to someone nearby - don't miss out, check /menu!\n\n🚨 **Best time to order is NOW for faster delivery and lower minimums.** If you wait until we're further out, your order might not qualify if it doesn't meet the higher minimum requirements."
        ]
    }
    
    # Use custom message or select from predefined
    if custom_message:
        selected_message = custom_message
    else:
        type_messages = messages.get(notification_type, messages["general"])
        selected_message = random.choice(type_messages)
    
    # Send notifications to selected regions
    notification_count = 0
    muted_count = 0
    region_stats = {}
    
    for region in selected_regions:
        region_sent = 0
        region_muted = 0
        
        for uid, reg in user_regions.items():
            if reg == region:
                if is_user_muted(uid):
                    region_muted += 1
                    muted_count += 1
                    continue
                
                try:
                    await context.bot.send_message(
                        chat_id=uid,
                        text=selected_message,
                        parse_mode="Markdown"
                    )
                    region_sent += 1
                    notification_count += 1
                except Exception as e:
                    print(f"⚠️ Failed to send notification to user {uid}: {e}")
        
        region_stats[region] = {'sent': region_sent, 'muted': region_muted}
    
    # Build stats summary
    stats_text = "\n".join([f"📍 **{region}:** {stats['sent']} sent, {stats['muted']} muted" 
                           for region, stats in region_stats.items()])
    
    # Clean up state
    if user_id in admin_custom_notification_state:
        del admin_custom_notification_state[user_id]
    
    # Show success message
    await query.edit_message_text(
        f"✅ **Multi-Region Notification Sent!**\n\n"
        f"🎯 **Target:** {len(selected_regions)} regions\n"
        f"📊 **Total Delivered:** {notification_count} users\n"
        f"🔕 **Total Skipped:** {muted_count} users\n\n"
        f"**Region Breakdown:**\n{stats_text}\n\n"
        f"📝 **Message:**\n{selected_message[:150]}{'...' if len(selected_message) > 150 else ''}",
        parse_mode="Markdown"
    )

# =================== Regional Banner System ===================
# (Note: bot.location.current_serving_region is defined in Location Tracking System above)

# =================== Spin Wheel System ===================
import random
from datetime import datetime, timedelta

def award_spins(user_id, count, reason="purchase"):
    """Award spins to a user and save to database"""
    try:
        with get_db_connection() as conn:
            if not conn:
                return False
            
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO user_spins (user_id, spin_count, total_spins_earned, updated_at)
                VALUES (%s, %s, %s, NOW())
                ON CONFLICT (user_id) DO UPDATE SET
                spin_count = user_spins.spin_count + EXCLUDED.spin_count,
                total_spins_earned = user_spins.total_spins_earned + EXCLUDED.total_spins_earned,
                updated_at = NOW()
            """, (int(user_id), count, count))
            
            conn.commit()
            
            print(f"🎡 Awarded {count} spin(s) to user {user_id} ({reason})")
            return True
    except Exception as e:
        print(f"❌ Error awarding spins: {e}")
        return False

def grant_welcome_spin(user_id):
    """Grant welcome spin to new verified users (one-time only)"""
    try:
        with get_db_connection() as conn:
            if not conn:
                return False
            
            cursor = conn.cursor()
            
            # Check if already claimed
            cursor.execute("SELECT welcome_spin_claimed FROM user_spins WHERE user_id = %s", (int(user_id),))
            result = cursor.fetchone()
            
            if result and result[0]:
                return False  # Already claimed
            
            # Grant welcome spin
            cursor.execute("""
                INSERT INTO user_spins (user_id, spin_count, total_spins_earned, welcome_spin_claimed, updated_at)
                VALUES (%s, 1, 1, TRUE, NOW())
                ON CONFLICT (user_id) DO UPDATE SET
                spin_count = user_spins.spin_count + 1,
                total_spins_earned = user_spins.total_spins_earned + 1,
                welcome_spin_claimed = TRUE,
                updated_at = NOW()
                WHERE user_spins.welcome_spin_claimed = FALSE
            """, (int(user_id),))
            
            conn.commit()
            
            print(f"🎁 Granted welcome spin to new user {user_id}")
            return True
    except Exception as e:
        print(f"❌ Error granting welcome spin: {e}")
        return False

def can_spin(user_id):
    """Check if user can spin (has spins + passed cooldown)"""
    try:
        with get_db_connection() as conn:
            if not conn:
                return False, "Database error"
            
            cursor = conn.cursor()
            cursor.execute("""
                SELECT spin_count, last_spin_time FROM user_spins WHERE user_id = %s
            """, (int(user_id),))
            
            result = cursor.fetchone()
            
            if not result:
                return False, "No spins available"
            
            spin_count, last_spin_time = result
            
            if spin_count <= 0:
                return False, "No spins available"
            
            if last_spin_time:
                cooldown_end = last_spin_time + timedelta(hours=24)
                if datetime.now() < cooldown_end:
                    time_left = cooldown_end - datetime.now()
                    hours = int(time_left.total_seconds() // 3600)
                    minutes = int((time_left.total_seconds() % 3600) // 60)
                    return False, f"Cooldown: {hours}h {minutes}m remaining"
            
            return True, "Ready to spin"
    except Exception as e:
        print(f"❌ Error checking spin eligibility: {e}")
        return False, "Error"

def use_spin(user_id):
    """Use a spin (decrement count, update timestamp)"""
    try:
        with get_db_connection() as conn:
            if not conn:
                return False
            
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE user_spins SET
                spin_count = spin_count - 1,
                last_spin_time = NOW(),
                total_spins_used = total_spins_used + 1,
                updated_at = NOW()
                WHERE user_id = %s AND spin_count > 0
            """, (int(user_id),))
            
            conn.commit()
            return True
    except Exception as e:
        print(f"❌ Error using spin: {e}")
        return False

def get_random_prize():
    """Get random prize based on weighted probabilities"""
    prizes = [
        # Legendary (2%) - 4/200
        {"type": "product", "value": "5star_8th", "rarity": "legendary", "weight": 4},
        
        # Epic (6% total) - 12/200
        {"type": "product", "value": "4star_8th", "rarity": "epic", "weight": 6},      # 3%
        {"type": "discount", "value": "8", "rarity": "epic", "weight": 6},             # 3%
        
        # Rare (10% total) - 20/200
        {"type": "product", "value": "3star_8th", "rarity": "rare", "weight": 10},     # 5%
        {"type": "product", "value": "2_prerolls", "rarity": "rare", "weight": 10},    # 5%
        
        # Uncommon (20% total) - 40/200
        {"type": "discount", "value": "5", "rarity": "uncommon", "weight": 20},        # 10%
        {"type": "product", "value": "1_preroll", "rarity": "uncommon", "weight": 20}, # 10%
        
        # Common (62%) - 124/200
        {"type": "none", "value": "better_luck", "rarity": "common", "weight": 124}
    ]
    
    total_weight = sum(p["weight"] for p in prizes)
    rand = random.randint(1, total_weight)
    
    current = 0
    for prize in prizes:
        current += prize["weight"]
        if rand <= current:
            return prize
    
    return prizes[-1]  # Fallback to common

def is_first_spin(user_id):
    """Check if this is the user's first spin ever - Uses permanent flag to prevent abuse"""
    try:
        with get_db_connection() as conn:
            if not conn:
                return False
            
            cursor = conn.cursor()
            # Check permanent flag - this persists across all deployments and prize expiries
            cursor.execute("""
                SELECT has_received_first_spin_bonus FROM user_spins WHERE user_id = %s
            """, (int(user_id),))
            result = cursor.fetchone()
            
            # If no record exists, this is their first spin
            # If record exists with FALSE, they haven't received bonus yet
            # If record exists with TRUE, they already got their bonus
            has_received_bonus = result[0] if result else False
            is_first = not has_received_bonus
            print(f"🎰 DEBUG: User {user_id} first spin check - Has received bonus: {has_received_bonus}, Is first: {is_first}")
            return is_first
    except Exception as e:
        print(f"❌ Error checking first spin: {e}")
        return False

def get_first_spin_prize():
    """Get guaranteed good prize for first-time spinners (Uncommon, Rare, or Epic only)"""
    first_spin_prizes = [
        # Epic (20% total) - 20/100
        {"type": "product", "value": "4star_8th", "rarity": "epic", "weight": 10},     # 10%
        {"type": "discount", "value": "8", "rarity": "epic", "weight": 10},            # 10%
        
        # Rare (50% total) - 50/100
        {"type": "product", "value": "3star_8th", "rarity": "rare", "weight": 25},     # 25%
        {"type": "product", "value": "2_prerolls", "rarity": "rare", "weight": 25},    # 25%
        
        # Uncommon (30% total) - 30/100
        {"type": "discount", "value": "5", "rarity": "uncommon", "weight": 15},        # 15%
        {"type": "product", "value": "1_preroll", "rarity": "uncommon", "weight": 15}, # 15%
    ]
    
    total_weight = sum(p["weight"] for p in first_spin_prizes)
    rand = random.randint(1, total_weight)
    
    current = 0
    for prize in first_spin_prizes:
        current += prize["weight"]
        if rand <= current:
            print(f"🎁 FIRST SPIN BONUS: Awarded {prize['rarity']} prize - {prize['value']}")
            return prize
    
    # Fallback to uncommon if something goes wrong
    return first_spin_prizes[-1]

def save_prize(user_id, prize):
    """Save won prize to database with 24hr expiry"""
    try:
        with get_db_connection() as conn:
            if not conn:
                return False
            
            cursor = conn.cursor()
            expires_at = datetime.now() + timedelta(hours=24)
            
            cursor.execute("""
                INSERT INTO spin_prizes (user_id, prize_type, prize_value, expires_at)
                VALUES (%s, %s, %s, %s)
            """, (int(user_id), prize["type"], prize["value"], expires_at))
            
            conn.commit()
            return True
    except Exception as e:
        print(f"❌ Error saving prize: {e}")
        return False

def mark_first_spin_bonus_received(user_id):
    """Mark that user has received their first spin bonus - permanent flag to prevent abuse"""
    try:
        with get_db_connection() as conn:
            if not conn:
                print(f"❌ Failed to mark first spin bonus: No DB connection")
                return False
            
            cursor = conn.cursor()
            # Use INSERT ... ON CONFLICT to safely set the flag
            cursor.execute("""
                INSERT INTO user_spins (user_id, has_received_first_spin_bonus)
                VALUES (%s, TRUE)
                ON CONFLICT (user_id) 
                DO UPDATE SET has_received_first_spin_bonus = TRUE
            """, (int(user_id),))
            
            conn.commit()
            print(f"✅ FIRST SPIN BONUS: Permanently marked for user {user_id} - cannot be abused after republish")
            return True
            
    except Exception as e:
        print(f"❌ Error marking first spin bonus: {e}")
        return False

def get_user_spin_count(user_id):
    """Get user's current spin count"""
    try:
        with get_db_connection() as conn:
            if not conn:
                return 0
            
            cursor = conn.cursor()
            cursor.execute("SELECT spin_count FROM user_spins WHERE user_id = %s", (int(user_id),))
            result = cursor.fetchone()
            
            return result[0] if result else 0
    except Exception as e:
        print(f"❌ Error getting spin count: {e}")
        return 0

def get_last_spin_prize(user_id):
    """Get user's most recent unexpired prize for display on spin menu"""
    try:
        with get_db_connection() as conn:
            if not conn:
                return None
            
            cursor = conn.cursor()
            # Get the most recent unexpired prize (no rarity column in DB)
            cursor.execute("""
                SELECT prize_type, prize_value, status, expires_at
                FROM spin_prizes 
                WHERE user_id = %s 
                AND expires_at > NOW()
                ORDER BY won_at DESC
                LIMIT 1
            """, (int(user_id),))
            
            result = cursor.fetchone()
            
            if result:
                prize_type, prize_value, status, expires_at = result
                
                # Determine rarity from prize type and value
                rarity = "common"
                if prize_type == "product":
                    if prize_value == "5star_8th":
                        rarity = "legendary"
                    elif prize_value == "4star_8th":
                        rarity = "epic"
                    elif prize_value == "3star_8th":
                        rarity = "rare"
                    elif prize_value == "2_prerolls":
                        rarity = "rare"
                    elif prize_value == "1_preroll":
                        rarity = "uncommon"
                elif prize_type == "discount":
                    if prize_value == "8":
                        rarity = "epic"
                    elif prize_value == "5":
                        rarity = "uncommon"
                
                return {
                    "type": prize_type,
                    "value": prize_value,
                    "rarity": rarity,
                    "status": status,
                    "expires_at": expires_at
                }
            return None
    except Exception as e:
        print(f"❌ Error getting last spin prize: {e}")
        return None

def format_last_prize_display(last_prize):
    """Format the last prize for display on spin menu"""
    if not last_prize:
        return ""
    
    # Rarity emoji mapping
    rarity_emoji = {
        "legendary": "🟡",
        "epic": "🟣",
        "rare": "🔵",
        "uncommon": "🟢",
        "common": "⚪"
    }
    
    emoji = rarity_emoji.get(last_prize["rarity"], "🎁")
    
    # Format prize description
    if last_prize["type"] == "discount":
        prize_text = f"${last_prize['value']} Off"
    elif last_prize["type"] == "product":
        product_map = {
            "5star_8th": "5⭐ 8th",
            "4star_8th": "4⭐ 8th", 
            "3star_8th": "3⭐ 8th",
            "2_prerolls": "2 Pre-Rolls",
            "1_preroll": "1 Pre-Roll"
        }
        prize_text = product_map.get(last_prize["value"], last_prize["value"])
    else:
        prize_text = "Better Luck Next Time"
    
    # Calculate time remaining
    from datetime import datetime
    expires_at = last_prize["expires_at"]
    time_left = expires_at - datetime.now()
    hours_left = int(time_left.total_seconds() / 3600)
    
    # Status indicator
    status_indicator = ""
    if last_prize["status"] == "consumed":
        status_indicator = " ✅"
    elif last_prize["status"] == "active":
        status_indicator = f" (expires in {hours_left}h)"
    
    return f"\n\n🎁 **Last Reward:** {emoji} {prize_text}{status_indicator}"

def get_active_spin_discounts(user_id):
    """Get all active, unexpired discount prizes for a user (for auto-apply)"""
    try:
        with get_db_connection() as conn:
            if not conn:
                return []
            
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, prize_value 
                FROM spin_prizes 
                WHERE user_id = %s 
                AND prize_type = 'discount' 
                AND status = 'active'
                AND expires_at > NOW()
                ORDER BY CAST(prize_value AS INTEGER) DESC
            """, (int(user_id),))
            
            results = cursor.fetchall()
            
            discounts = [{"id": row[0], "amount": int(row[1])} for row in results]
            print(f"💰 DEBUG: Found {len(discounts)} active discount prizes for user {user_id}: {discounts}")
            return discounts
    except Exception as e:
        print(f"❌ Error getting active spin discounts: {e}")
        return []

def mark_prize_consumed(prize_id, order_id, applied_amount):
    """Mark a prize as consumed after order placement"""
    try:
        with get_db_connection() as conn:
            if not conn:
                return False
            
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE spin_prizes 
                SET status = 'consumed',
                    applied_order_id = %s,
                    applied_amount = %s,
                    applied_at = NOW(),
                    claimed = true,
                    claimed_at = NOW()
                WHERE id = %s
            """, (order_id, applied_amount, prize_id))
            
            conn.commit()
            print(f"✅ Prize {prize_id} marked as consumed for order {order_id} (${applied_amount} applied)")
            return True
    except Exception as e:
        print(f"❌ Error marking prize as consumed: {e}")
        return False

# =================== Data Persistence System - PostgreSQL ===================
# Database operations now in bot.database module
import psycopg2
from psycopg2.extras import Json

def get_db_connection():
    """Get database connection using environment variables - wrapper for db.get_db_connection()"""
    return db.get_db_connection()

def save_bot_data():
    """Save NON-PRODUCT bot data to PostgreSQL database - wrapper for db.save_bot_data()"""
    db.save_bot_data(
        verified_users, blocked_users, hidden_unlocked, user_regions, user_purchase_count,
        user_referral_codes, combo_templates, user_verification_data, user_addresses,
        user_cart, user_orders, user_reup_settings, referral_tracking, user_referral_rewards,
        is_shop_open, fire_sale_discounts, bot.location.current_serving_region, is_sale_active,
        minimum_order_amount, menu_image_url, menu_media, daily_announcements,
        original_prices_backup, shop_unlocked, gate_message, allow_conditional_orders,
        distance_tiers, payment_methods
    )

# REMOVED: Deprecated save_products_to_database() function that was overwriting the working version
# The correct version is at line 2535 which takes products_data as a parameter

def update_product_availability(category, product_index, disabled):
    """Update a specific product's disabled status directly in database"""
    try:
        with get_db_connection() as conn:
            if not conn:
                print("❌ No database connection for product update")
                return False
            
            cursor = conn.cursor()
            
            # Get current product data
            cursor.execute("SELECT product_data FROM products WHERE category = 'all_categories'")
            result = cursor.fetchone()
            
            if not result:
                print("❌ No product data found in database")
                return False
            
            products_data = result[0]
            
            # Update the specific product's disabled status
            if category in products_data and product_index < len(products_data[category]):
                products_data[category][product_index]['disabled'] = disabled
                
                # Save updated data back to database
                cursor.execute("""
                    UPDATE products SET 
                    product_data = %s, 
                    updated_at = NOW() 
                    WHERE category = 'all_categories'
                """, (Json(products_data),))
                
                conn.commit()
                
                status = "disabled" if disabled else "enabled"
                product_name = products_data[category][product_index].get('name', 'Unknown')
                print(f"✅ ADMIN: Product '{product_name}' is now {status} (DB updated)")
                return True
            else:
                print("❌ Product not found in database")
                return False
            
    except Exception as e:
        print(f"❌ Error updating product availability: {e}")
        return False

def load_all_products_for_admin():
    """Load ALL products into fallback_products for admin editing operations"""
    global fallback_products
    
    try:
        with get_db_connection() as conn:
            if not conn:
                print("❌ Failed to load products for admin - no database connection")
                return False
            
            cursor = conn.cursor()
            cursor.execute("SELECT product_data FROM products WHERE category = 'all_categories'")
            result = cursor.fetchone()
            
            if result and result[0]:
                saved_products = result[0]
                fallback_products.clear()
                fallback_products.update(saved_products)
                
                # Add backward compatibility for new product fields
                for category in fallback_products:
                    for product in fallback_products[category]:
                        if 'short_description' not in product:
                            product['short_description'] = ''
                        if 'price_override' not in product:
                            product['price_override'] = {}
                        if 'disabled' not in product:
                            product['disabled'] = False
                
                total_products = sum(len(products) for products in fallback_products.values())
                print(f"✅ Loaded all {total_products} products for admin operations")
                return True
            else:
                print("❌ No products found in database")
                return False
            
    except Exception as e:
        print(f"❌ Error loading all products for admin: {e}")
        return False

def load_bot_data():
    """Load all bot data from PostgreSQL database"""
    global fallback_products, hidden_unlocked, verified_users, combo_templates, user_addresses, user_regions
    global user_cart, user_orders, user_purchase_count, user_reup_settings
    global is_shop_open, fire_sale_discounts
    global is_sale_active, original_prices_backup, menu_image_url, menu_media, daily_announcements
    global user_referral_codes, referral_tracking, user_referral_rewards, user_verification_data, blocked_users
    global minimum_order_amount, shop_unlocked, gate_message, allow_conditional_orders, distance_tiers, payment_methods
    
    try:
        with get_db_connection() as conn:
            if not conn:
                print("🔄 Starting with fresh data (no database connection)...")
                return
            
            cursor = conn.cursor()
            
            # Load bot configuration
            cursor.execute("SELECT key, value_text, value_number, value_boolean, value_json FROM bot_config")
            config_rows = cursor.fetchall()
            
            config_data = {row[0]: {'text': row[1], 'number': row[2], 'boolean': row[3], 'json': row[4]} for row in config_rows}
        
            is_shop_open = config_data.get('is_shop_open', {}).get('boolean', True)
            # Fix KeyError: 'data' - safely access JSON values
            fire_sale_config = config_data.get('fire_sale_discounts', {})
            if fire_sale_config and fire_sale_config.get('json'):
                fire_sale_discounts.update(fire_sale_config['json'])
            fire_sale_discounts.setdefault('syrup', 15)
            fire_sale_discounts.setdefault('pills', 8)
            bot.location.current_serving_region = config_data.get('bot.location.current_serving_region', {}).get('text', "North Philly")
            is_sale_active = config_data.get('is_sale_active', {}).get('boolean', False)
            minimum_order_amount = config_data.get('minimum_order_amount', {}).get('number', 30.0)
            menu_image_url = config_data.get('menu_image_url', {}).get('text')
            # Fix KeyError: 'data' - safely access JSON values
            menu_media_config = config_data.get('menu_media', {})
            menu_media = menu_media_config.get('json') if menu_media_config else None
            daily_announcements.clear()
            # Fix KeyError: 'data' - safely access JSON values
            announcements_config = config_data.get('daily_announcements', {})
            if announcements_config and announcements_config.get('json'):
                daily_announcements.update(announcements_config['json'])
            original_prices_backup.clear()
            # Fix KeyError: 'data' - safely access JSON values
            prices_config = config_data.get('original_prices_backup', {})
            if prices_config and prices_config.get('json'):
                original_prices_backup.update(prices_config['json'])
            shop_unlocked = config_data.get('shop_unlocked', {}).get('boolean', False)
            gate_message = config_data.get('gate_message', {}).get('text', '')
            allow_conditional_orders = config_data.get('allow_conditional_orders', {}).get('boolean', True)
            distance_tiers_config = config_data.get('distance_tiers', {})
            if distance_tiers_config and distance_tiers_config.get('json'):
                global distance_tiers
                loaded_tiers = distance_tiers_config['json']
            
                # Convert old list format to new dictionary format for compatibility
                if isinstance(loaded_tiers, list):
                    print("🔄 Converting distance_tiers from old list format to new dict format")
                    distance_tiers = {
                        '0-14': 20,
                        '15-25': 30,
                        '26-35': 45,
                        '36-45': 65,
                        '46+': 100
                    }
                else:
                    # Already in dict format
                    distance_tiers = loaded_tiers
        
            # Load payment methods
            payment_methods_config = config_data.get('payment_methods', {})
            if payment_methods_config and payment_methods_config.get('json'):
                payment_methods.update(payment_methods_config['json'])
        
            # OPTIMIZED: Load only product count at startup, not full product data
            # Products will be loaded on-demand when users browse categories
            cursor.execute("SELECT product_data FROM products WHERE category = 'all_categories'")
            product_row = cursor.fetchone()
            if product_row:
                # Database has products - count them but don't load into memory yet
                saved_products = product_row[0]
                total_db_products = sum(len(products) for products in saved_products.values() if products)
            
                if total_db_products > 0:
                    # Clear fallback_products - products will be loaded on-demand
                    fallback_products.clear()
                    print(f"✅ Products: loaded on-demand (optimized) - {total_db_products} available")
                else:
                    print("⚠️ Database empty - no products available")
            else:
                print("⚠️ No products in database")
        
            # Load combo templates
            combo_templates.clear()
            cursor.execute("SELECT template_data FROM combo_templates ORDER BY created_at")
            template_rows = cursor.fetchall()
            combo_templates.extend([row[0] for row in template_rows])
        
            # Create default templates if none exist
            if not combo_templates:
                print("🎯 Creating default combo templates...")
                default_templates = [
                    {
                        'id': 'template_001',
                        'name': 'Flower + Cart Combo',
                        'description': 'Choose any flower and cart combination',
                        'categories': ['🌿 Flower', '🖊️ Carts'],
                        'discount_amount': 15,
                        'min_products': 2,
                        'max_products': 2,
                        'enabled': True,
                        'created_by': 'system',
                        'created_date': '2025-09-17'
                    },
                    {
                        'id': 'template_002',
                        'name': 'Shroom + Flower Combo',
                        'description': 'Mix and match shrooms with flower',
                        'categories': ['🍄 Shrooms', '🌿 Flower'],
                        'discount_amount': 12,
                        'min_products': 2,
                        'max_products': 2,
                        'enabled': True,
                        'created_by': 'system',
                        'created_date': '2025-09-17'
                    },
                    {
                        'id': 'template_003',
                        'name': 'Triple Mix Combo',
                        'description': 'Pick from all three categories',
                        'categories': ['🌿 Flower', '🖊️ Carts', '🍄 Shrooms', '🧪 Syrup', '💊 Pills'],
                        'discount_amount': 18,
                        'min_products': 2,
                        'max_products': 3,
                        'enabled': True,
                        'created_by': 'system',
                        'created_date': '2025-09-17'
                    }
                ]
                combo_templates.extend(default_templates)
                save_bot_data()  # Save the default templates
                print(f"✅ Created {len(default_templates)} default combo templates")
        
            # Load all users
            cursor.execute("""
                SELECT user_id, is_verified, is_blocked, region, purchase_count, 
                       referral_code, has_hidden_access 
                FROM users
            """)
            user_rows = cursor.fetchall()
        
            # Clear all user data structures
            verified_users.clear()
            blocked_users.clear()
            hidden_unlocked.clear()
            user_regions.clear()
            user_purchase_count.clear()
            user_referral_codes.clear()
        
            for user_id, is_verified, is_blocked, region, purchase_count, referral_code, has_hidden_access in user_rows:
                if is_verified:
                    verified_users.add(user_id)
                if is_blocked:
                    blocked_users.add(user_id)
                if has_hidden_access:
                    hidden_unlocked.add(user_id)
                if region:
                    user_regions[user_id] = region
                if purchase_count:
                    user_purchase_count[user_id] = purchase_count
                if referral_code:
                    user_referral_codes[user_id] = referral_code
        
            # Load user verification data
            cursor.execute("SELECT user_id, additional_data FROM user_verification_data")
            verification_rows = cursor.fetchall()
            user_verification_data.clear()
            for user_id, data in verification_rows:
                # Handle data safely - it could be a dict or None
                if isinstance(data, dict):
                    user_verification_data[user_id] = data
                else:
                    user_verification_data[user_id] = {}
        
            # Load user addresses
            cursor.execute("SELECT user_id, address_data FROM user_addresses")
            address_rows = cursor.fetchall()
            user_addresses.clear()
            for user_id, address_data in address_rows:
                user_addresses[user_id] = address_data
        
            # Load user carts
            cursor.execute("SELECT user_id, cart_data FROM user_carts")
            cart_rows = cursor.fetchall()
            user_cart.clear()
            for user_id, cart_data in cart_rows:
                user_cart[user_id] = cart_data
        
            # Load user orders
            cursor.execute("SELECT user_id, orders_data FROM user_orders")
            order_rows = cursor.fetchall()
            user_orders.clear()
            for user_id, orders_data in order_rows:
                user_orders[user_id] = orders_data
        
            # Load user reup settings
            cursor.execute("SELECT user_id, mute_days, auto_alerts_enabled FROM user_reup_settings")
            reup_rows = cursor.fetchall()
            user_reup_settings.clear()
            for user_id, mute_days, auto_alerts_enabled in reup_rows:
                user_reup_settings[user_id] = {
                    'mute_days': mute_days,
                    'mute_until': None  # Will be properly handled with datetime conversion if needed
                }
        
            # Load referral tracking
            cursor.execute("SELECT referrer_id, referred_id FROM referral_tracking")
            referral_rows = cursor.fetchall()
            referral_tracking.clear()
            for referrer_id, referred_id in referral_rows:
                referral_tracking[referrer_id] = referred_id
        
            # Load user referral rewards
            cursor.execute("SELECT user_id, rewards_data FROM user_referral_rewards")
            rewards_rows = cursor.fetchall()
            user_referral_rewards.clear()
            for user_id, rewards_data in rewards_rows:
                user_referral_rewards[user_id] = rewards_data
        
            cursor.close()
            conn.close()
        
            print(f"✅ Bot data loaded from database successfully!")
        
        # Migrate users to 24-hour auto-mute default
        migrated_count = 0
        for user_id, settings in user_reup_settings.items():
            if settings.get('mute_days', 0) == 0:
                user_reup_settings[user_id]['mute_days'] = 1
                migrated_count += 1
                
        if migrated_count > 0:
            save_bot_data()  # Save migration changes
            print(f"🔄 Migrated {migrated_count} users to 24-hour auto-mute default")
        
        fallback_data = get_products_for_user()
        total_products = sum(len(products_list) for products_list in fallback_data.values())
        print(f"📦 Products: {total_products}")
        print(f"👥 User addresses: loaded on-demand (optimized)")
        print(f"🛒 User carts: {len(user_cart)} active carts")
        print(f"🎯 Combo templates: {len(combo_templates)}")
        
    except Exception as e:
        print(f"❌ Error loading bot data from database: {e}")
        import traceback
        traceback.print_exc()  # Print full stack trace to identify exact location
        print("🔄 Starting with fresh data...")

# Auto-save data periodically
async def auto_save_data(context=None):
    """Auto-save data periodically"""
    save_bot_data()

# Regional coordinates for automatic detection (will be filled from your map)
region_coordinates = {
    "North Philly": {
        "boundaries": [],  # Will add coordinate boundaries from your map
        "center": (39.9912, -75.1340)  # Approximate center coordinates
    },
    "Northeast Philly": {
        "boundaries": [],
        "center": (40.0348, -75.0707)
    },
    "West Philly": {
        "boundaries": [],
        "center": (39.9559, -75.2160)
    },
    "Southwest / Darby": {
        "boundaries": [],
        "center": (39.9207, -75.2590)
    },
    "South Philly": {
        "boundaries": [],
        "center": (39.9140, -75.1709)
    },
    "Upper North": {
        "boundaries": [],
        "center": (40.0370, -75.1558)
    },
    "North Jersey": {
        "boundaries": [],
        "center": (40.0417, -74.8618)
    },
    "South Jersey": {
        "boundaries": [],
        "center": (39.9042, -75.0893)
    },
    "309 / County": {
        "boundaries": [],
        "center": (40.1462, -75.1178)
    },
    "Norristown / KOP": {
        "boundaries": [],
        "center": (40.1217, -75.3399)
    }
}
user_last_reup = {}
# products_cache already initialized above - don't reinitialize

# ========== Quantity Selector & Re-Up Features ==========
region_last_reup_sent = {}  # Track last reup send time per region
REGION_REUP_TIMEOUT = timedelta(minutes=30)  # Reup cooldown window
REUP_SUPPLY_DURATION = timedelta(days=5)  # How long supply typically lasts before reup needed

# =================== Enhanced Bot Handlers ===================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    user_first_name = update.effective_user.first_name
    user_last_name = update.effective_user.last_name
    username = update.effective_user.username
    
    # Extract referral code from deep link (?start=CODE)
    referral_code_from_link = context.args[0].strip() if context.args else None
    
    # If user came via invalid referral link and gate is closed, show error
    if referral_code_from_link and not is_user_verified(user_id) and not shop_unlocked:
        if not validate_referral_code(referral_code_from_link):
            await update.message.reply_text(
                "❌ **Invalid Referral Link**\n\n"
                "The referral link you used is not valid or may have expired.\n\n"
                "🔑 Please contact the person who shared the link\n"
                "💬 Or contact admin for a new referral code\n\n"
                "Use /start to see verification options.",
                parse_mode="Markdown"
            )
            return
    
    # Check verification status using centralized helper - pass referral code for tracking
    # This handles both open gate and closed gate scenarios with proper referral tracking
    is_verified, verification_data, newly_verified = check_verified_or_redirect(
        user_id, 
        user_first_name,
        referral_code=referral_code_from_link,
        user_last_name=user_last_name,
        username=username
    )
    if not is_verified:
        message_text, keyboard = verification_data
        await update.message.reply_text(
            message_text,
            reply_markup=keyboard,
            parse_mode="Markdown"
        )
        return
    
    # Admin notifications now handled during region selection for better reliability
    
    # Generate detailed region buttons with pins and user counts (match show_main_menu format)
    region_buttons = []
    for region in REGIONS.keys():
        user_count = len([uid for uid, reg in user_regions.items() if reg == region])
        region_buttons.append([InlineKeyboardButton(f"📍 {region} ({user_count} users)", callback_data=f"region_{region}")])
    
    # Use same detailed message format as show_main_menu
    message_text = (
        f"🗺️ **Welcome to TTK!**\n\n"
        f"📍 **Please select your delivery region first:**\n\n"
        f"This helps us send you location-specific updates and ensures you get notifications for your area only.\n\n"
        f"⬇️ **Choose your region:**"
    )
    
    await update.message.reply_text(
        message_text,
        reply_markup=InlineKeyboardMarkup(region_buttons),
        parse_mode="Markdown"
    )

async def handle_region_preview(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Step 1: Show region details and confirmation options"""
    query = update.callback_query
    if query is None:
        return
    
    await query.answer()
    
    user_id = query.from_user.id
    region = query.data.replace("region_", "")
    
    # Get neighborhoods/counties for this region
    neighborhoods = REGIONS.get(region, [])
    neighborhood_list = "\n• ".join(neighborhoods) if neighborhoods else "No specific areas listed"
    
    # Create confirmation message
    message_text = (
        f"📍 **{region}**\n\n"
        f"🏘️ **Areas in this region:**\n• {neighborhood_list}\n\n"
        f"📱 **Phone - What this means:**\n"
        f"You will be receiving alerts when the shop is heading to or arrives in the {region} area.\n\n"
        f"✅ **Additional details:**\n"
        f"• Your orders will show '{region} customer'\n"
        f"• You can change this anytime in Notifications ⚙️\n\n"
        f"🎯 **Is this your region?**"
    )
    
    # Create back/confirm buttons
    buttons = [
        [InlineKeyboardButton("🔙 Back to Regions", callback_data="back_to_regions")],
        [InlineKeyboardButton(f"✅ Confirm {region}", callback_data=f"confirm_region_{region}")]
    ]
    
    await query.edit_message_text(
        message_text,
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="Markdown"
    )

async def handle_region_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Step 2: Confirm and set the selected region"""
    query = update.callback_query
    if query is None:
        return
    
    await query.answer()

    user_id = query.from_user.id
    region = query.data.replace("confirm_region_", "")
    
    # Check if this is a region change
    old_region = user_regions.get(user_id)
    is_region_change = old_region and old_region != region
    
    # Set the user's region
    user_regions[user_id] = region
    
    # Check if admin notification is needed for new user (reliable trigger point)
    if user_id in user_verification_data:
        user_data = user_verification_data[user_id]
        if user_data.get('admin_notification_pending', False):
            try:
                # Build admin notification data from stored verification info
                admin_notification_data = {
                    'user_id': user_id,
                    'first_name': user_data.get('first_name', 'Unknown'),
                    'last_name': user_data.get('last_name', ''),
                    'username': user_data.get('username', ''),
                    'verification_code': user_data.get('referred_by_code', 'Unknown'),
                    'verification_method': user_data.get('verification_method', 'unknown'),
                    'referrer_name': 'No Referral Required' if user_data.get('verification_method') == 'open_gate' else user_data.get('referrer_name', 'Unknown'),
                    'join_date': user_data.get('join_date', datetime.now().strftime('%Y-%m-%d')),
                    'selected_region': region
                }
                
                # Send admin notification
                await send_admin_notification(context, "user_verified", admin_notification_data)
                
                # Mark notification as sent to prevent duplicates
                user_verification_data[user_id]['admin_notification_pending'] = False
                save_bot_data()
                
                print(f"📨 Admin notification sent for new user {user_id} selecting region {region}")
                
            except Exception as e:
                print(f"⚠️ Failed to send admin notification for user {user_id}: {e}")
    
    if is_region_change:
        # Show region change notification (like in your screenshot)
        message_text = (
            f"📍 **Region Updated!**\n\n"
            f"🔄 **From:** {old_region}\n"
            f"🎯 **To:** {region}\n\n"
            f"✅ **Notification Settings:**\n"
            f"• You'll get ALL notifications for {region}\n"
            f"• Your orders will show '{region} customer'\n"
            f"• Location-specific updates will reach you\n"
            f"• Your mute settings still apply after purchases\n\n"
            f"🎯 **All set!** You're now registered for {region} notifications."
        )
        
        buttons = [
            [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
        ]
        
        # For region changes, show with back button
        await query.edit_message_text(
            message_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    else:
        # New user welcome
        examples = ", ".join(REGIONS[region])
        message_text = (
            f"✅ **Welcome to {region}!**\n\n"
            f"📌 **Example areas:** _{examples}_\n\n"
            f"🎯 **You're all set!** You'll now receive:\n"
            f"• Location-specific updates for {region}\n"
            f"• Notifications when we're in your area\n"
            f"• Priority access to regional deals\n\n"
            f"🛍️ Use /menu to start shopping!"
        )
        
        # Show welcome message first (no button needed)
        await query.edit_message_text(
            message_text,
            parse_mode="Markdown"
        )
        
        # Automatically show main menu below
        await show_main_menu(query, context, user_id, is_callback=True)

async def handle_quick_order(query, context, user_id):
    """Handle Quick Order - show confirmation screen for adding items from user's last order"""
    await query.answer()
    
    # Check if user has any previous orders
    user_order_history = user_orders.get(user_id, [])
    if not user_order_history:
        await safe_edit_or_replace_message(
            query,
            "⚡ **Quick Order**\n\n"
            "❌ No previous orders found!\n\n"
            "📝 **How it works:**\n"
            "• Quick Order adds items from your last order\n"
            "• Perfect for reordering your favorites\n"
            "• Only works after you've placed at least one order\n\n"
            "🛍️ **Next Step:** Browse products to place your first order!",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🛍️ Browse Products", callback_data="browse_products")],
                [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
            ]),
            parse_mode="Markdown"
        )
        return
    
    # Get the most recent confirmed or completed order (ready for reordering)
    completed_orders = [order for order in user_order_history if order.get('status') in ['completed', 'confirmed']]
    if not completed_orders:
        await safe_edit_or_replace_message(
            query,
            "⚡ **Quick Order**\n\n"
            "❌ No confirmed orders found!\n\n"
            "📝 All your previous orders appear to be cancelled or incomplete.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🛍️ Browse Products", callback_data="browse_products")],
                [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
            ]),
            parse_mode="Markdown"
        )
        return
    
    last_order = completed_orders[-1]
    last_order_items = last_order.get('items', [])
    
    if not last_order_items:
        await safe_edit_or_replace_message(
            query,
            "⚡ **Quick Order**\n\n"
            "❌ Your last order was empty!\n\n"
            "🔍 Unable to find items in your most recent order.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🛍️ Browse Products", callback_data="browse_products")],
                [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
            ]),
            parse_mode="Markdown"
        )
        return
    
    # Show confirmation screen with preview of items
    items_preview = []
    for i, item in enumerate(last_order_items[:5]):  # Show first 5 items
        if isinstance(item, str):
            items_preview.append(f"• {item}")
        else:
            item_name = item.get('name', 'Unknown Item')
            items_preview.append(f"• {item_name}")
    
    if len(last_order_items) > 5:
        items_preview.append(f"• ... and {len(last_order_items) - 5} more items")
    
    confirmation_text = (
        "⚡ **Quick Order Confirmation**\n\n"
        "🔄 **Add the same items as your last order?**\n\n"
        f"📦 **Your last order contained ({len(last_order_items)} items):**\n"
        + "\n".join(items_preview) +
        "\n\n❓ **Would you like to add these items to your cart?**"
    )
    
    await safe_edit_or_replace_message(
        query,
        confirmation_text,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Yes, Add to Cart", callback_data="confirm_quick_order")],
            [InlineKeyboardButton("❌ No, Go Back", callback_data="cancel_quick_order")]
        ]),
        parse_mode="Markdown"
    )

def get_canonical_size_from_order(item_name, item_quantity, found_category):
    """Extract canonical quantity type from order item with robust pattern matching"""
    if not item_quantity:
        return None
        
    # Normalize the quantity string for better matching
    qty_lower = item_quantity.lower()
    
    # Comprehensive pattern matching for different quantity representations
    if any(pattern in qty_lower for pattern in ['🥝', '14g', 'half', '1/2']):
        return 'half'
    elif any(pattern in qty_lower for pattern in ['🎱', '3.5g', '8th', 'eighth', '1/8']):
        return '8th'
    elif any(pattern in qty_lower for pattern in ['🪙', '7g', '7th']):
        return '7th'
    elif any(pattern in qty_lower for pattern in ['🧅🧅', '56g', '2oz', 'double']):
        return '2oz'
    elif any(pattern in qty_lower for pattern in ['🧅', '28g', 'oz', 'ounce']):
        return 'ounce'
    elif any(pattern in qty_lower for pattern in ['🍔', 'qp', 'quarter', 'quad']):
        return 'qp'
    elif any(pattern in qty_lower for pattern in ['1pc', '1 pc']):
        return '1pc'
    elif any(pattern in qty_lower for pattern in ['2pc', '2 pc']):
        return '2pc'
    elif any(pattern in qty_lower for pattern in ['3pc', '3 pc']):
        return '3pc'
    elif any(pattern in qty_lower for pattern in ['4pc', '4 pc']):
        return '4pc'
    elif any(pattern in qty_lower for pattern in ['5pc', '5 pc']):
        return '5pc'
    elif any(pattern in qty_lower for pattern in ['1l', '1 line']):
        return '1l'
    elif any(pattern in qty_lower for pattern in ['2l', '2 line']):
        return '2l'
    elif any(pattern in qty_lower for pattern in ['4l', '4 line']):
        return '4l'
    elif any(pattern in qty_lower for pattern in ['8l', '8 line']):
        return '8l'
    elif any(pattern in qty_lower for pattern in ['pint']):
        return 'pint'
    elif any(pattern in qty_lower for pattern in ['1 pill', '1pill', '(1)']):
        return '1'
    elif any(pattern in qty_lower for pattern in ['2 pill', '2pill', '(2)']):
        return '2'
    elif any(pattern in qty_lower for pattern in ['4 pill', '4pill', '(4)']):
        return '4'
    elif any(pattern in qty_lower for pattern in ['5 pill', '5pill', '(5)']):
        return '5'
    
    # Also check the item name for quantity info (fallback)
    if item_name:
        name_lower = item_name.lower()
        if '(half)' in name_lower or 'half' in name_lower:
            return 'half'
        elif '(8th)' in name_lower or '(eighth)' in name_lower:
            return '8th'
        elif '(7th)' in name_lower:
            return '7th'
        elif '(oz)' in name_lower or '(ounce)' in name_lower:
            return 'ounce'
        elif '(qp)' in name_lower or '(quarter)' in name_lower:
            return 'qp'
        elif '(1)' in name_lower:
            return '1'
        elif '(2)' in name_lower:
            return '2'
        elif '(4)' in name_lower:
            return '4'
        elif '(5)' in name_lower:
            return '5'
    
    return None

async def handle_confirm_quick_order(query, context, user_id):
    """Handle confirmation of Quick Order - add items from user's last order to current cart"""
    await query.answer()
    
    # Simple idempotency guard to prevent double-tap duplicates
    current_time = time.time()
    if user_id in quick_order_processing:
        last_process_time = quick_order_processing[user_id]
        if current_time - last_process_time < 3:  # 3 second cooldown
            await safe_edit_or_replace_message(
                query,
                "⏳ **Already processing your Quick Order...**\n\nPlease wait for the current request to complete.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
                ]),
                parse_mode="Markdown"
            )
            return
    
    # Mark user as processing Quick Order
    quick_order_processing[user_id] = current_time
    
    # Get user's order history (validation already done in handle_quick_order)
    user_order_history = user_orders.get(user_id, [])
    completed_orders = [order for order in user_order_history if order.get('status') in ['completed', 'confirmed']]
    
    if not completed_orders:
        await safe_edit_or_replace_message(
            query,
            "❌ **Error:** No confirmed orders found!",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
            ]),
            parse_mode="Markdown"
        )
        return
    
    last_order = completed_orders[-1]
    last_order_items = last_order.get('items', [])
    
    # Initialize user cart if needed
    if user_id not in user_cart:
        user_cart[user_id] = []
    
    # Get current product data for proper validation and pricing
    products_data = get_products_for_user(user_id)
    
    # Validate and add items to cart using proper cart pathway
    added_items = []
    unavailable_items = []
    
    for item in last_order_items:
        # Handle both string format (current) and dictionary format (future)
        if isinstance(item, str):
            # Parse string format like "White Cherry Gelato🦙🍒 (7th)" 
            item_name = item
            # Extract product name (everything before the last parentheses)
            if '(' in item and ')' in item:
                original_name = item.rsplit('(', 1)[0].strip()
                quantity_part = item.rsplit('(', 1)[1].rstrip(')')
            else:
                original_name = item.strip()
                quantity_part = ''
            is_combo = '🎯' in item or 'Combo' in item
            item_category = ''
            item_quantity = quantity_part
        else:
            # Dictionary format
            item_name = item.get('name', 'Unknown Item')
            original_name = item.get('original_name', item_name)
            is_combo = item.get('is_combo', False)
            item_category = item.get('category', '')
            item_quantity = item.get('quantity', '')
        
        # Skip combos for now - they require complex template rebuilding
        if is_combo:
            unavailable_items.append(f"❌ {item_name} (combos must be rebuilt manually)")
            continue
        
        # Find the current product in the catalog
        current_product = None
        found_category = None
        
        for category, products in products_data.items():
            for product in products:
                if product.get('original_name') == original_name:
                    current_product = product
                    found_category = category
                    break
            if current_product:
                break
        
        if not current_product:
            unavailable_items.append(f"❌ {item_name} (no longer in catalog)")
            continue
        
        # Use the same validation as normal add-to-cart flow
        if not ensure_product_available(current_product, "quick order validation"):
            unavailable_items.append(f"❌ {item_name} (out of stock)")
            continue
        
        # Extract quantity type using robust parsing
        quantity_type = get_canonical_size_from_order(item_name, item_quantity, found_category)
        
        # If still no quantity found, try to get first available from product
        if not quantity_type and current_product.get('prices'):
            if isinstance(current_product['prices'], list):
                # Extract first available quantity from price list
                for price_str in current_product['prices']:
                    if '🥝' in price_str or '14g' in price_str:
                        quantity_type = 'half'
                        break
                    elif '🎱' in price_str or '3.5g' in price_str:
                        quantity_type = '8th'
                        break
                    elif '🪙' in price_str or '7g' in price_str:
                        quantity_type = '7th'
                        break
            else:
                # Dictionary format - get first available
                available_qtys = [qty for qty in current_product['prices'] if current_product['prices'][qty]]
                quantity_type = available_qtys[0] if available_qtys else None
        
        if not quantity_type:
            unavailable_items.append(f"❌ {item_name} (no valid quantity found)")
            continue
        
        # Use standard pricing pipeline that applies fire sale discounts
        current_price = get_canonical_price(current_product, quantity_type, found_category)
        if current_price is None:
            unavailable_items.append(f"❌ {item_name} (pricing unavailable)")
            continue
            
        # Apply fire sale discount if active (same as normal add-to-cart flow)
        global is_sale_active
        final_price = current_price
        savings_amount = 0
        
        if is_sale_active and found_category in ['🌿 Flower', '🍄 Shrooms', '💊 Pills']:
            # Use the same fire sale pricing as the normal cart system
            fire_sale_price = get_fire_sale_discounted_price(current_price, quantity_type)
            if fire_sale_price < current_price:
                savings_amount = current_price - fire_sale_price
                final_price = fire_sale_price
        
        # Check if item already exists in cart for merging (match by original_name + quantity)
        existing_item_index = None
        for i, existing_item in enumerate(user_cart[user_id]):
            if (existing_item.get('original_name') == current_product['original_name'] and 
                existing_item.get('quantity') == get_quantity_display_text(quantity_type, found_category)):
                existing_item_index = i
                break
        
        if existing_item_index is not None:
            # Item already exists - for now just skip to avoid quantity confusion
            added_items.append(f"⚠️ {current_product['name']} ({get_quantity_display_text(quantity_type, found_category)}) - already in cart")
        else:
            # Create proper cart item using exact schema as normal add-to-cart
            cart_item = {
                "name": current_product['name'],
                "original_name": current_product['original_name'],
                "price": final_price,
                "original_price": current_price if savings_amount > 0 else None,
                "savings": savings_amount if savings_amount > 0 else None,
                "quantity": get_quantity_display_text(quantity_type, found_category),
                "category": found_category,
                "is_combo": False
            }
            
            user_cart[user_id].append(cart_item)
            added_items.append(f"✅ {current_product['name']} ({get_quantity_display_text(quantity_type, found_category)})")
    
    # Save cart changes
    save_bot_data()
    
    # Prepare feedback message
    total_items = len(added_items) + len(unavailable_items)
    message_parts = [
        "⚡ **Quick Order Complete!**\n",
        f"📦 **Processed {total_items} items from your last order**\n"
    ]
    
    if added_items:
        message_parts.extend([
            f"\n✅ **Added to Cart ({len(added_items)} items):**",
            "\n".join([f"• {item}" for item in added_items[:10]])  # Limit display
        ])
        if len(added_items) > 10:
            message_parts.append(f"• ... and {len(added_items) - 10} more items")
    
    if unavailable_items:
        message_parts.extend([
            f"\n\n❌ **Unavailable ({len(unavailable_items)} items):**",
            "\n".join([f"• {item}" for item in unavailable_items[:5]])  # Limit display
        ])
        if len(unavailable_items) > 5:
            message_parts.append(f"• ... and {len(unavailable_items) - 5} more items")
    
    if not added_items:
        message_parts.extend([
            "\n\n😔 **No items could be added** - all items from your last order are currently out of stock.",
            "\n\n🛍️ **Suggestion:** Browse our current products for new items!"
        ])
    
    # Prepare response buttons
    buttons = []
    if added_items:
        current_cart_size = len(user_cart.get(user_id, []))
        cart_text = f"🛒 View Cart ({current_cart_size})" if current_cart_size > 0 else "🛒 View Cart"
        buttons.append([InlineKeyboardButton(cart_text, callback_data="view_cart")])
    
    buttons.extend([
        [InlineKeyboardButton("🛍️ Browse Products", callback_data="browse_products")],
        [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
    ])
    
    await safe_edit_or_replace_message(
        query,
        "\n".join(message_parts),
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="Markdown"
    )

# Simple idempotency tracking to prevent double-tap confirmations
quick_order_processing = {}

async def handle_cancel_quick_order(query, context, user_id):
    """Handle cancellation of Quick Order - return to main menu"""
    await query.answer()
    
    # Clear any processing state for this user
    if user_id in quick_order_processing:
        del quick_order_processing[user_id]
    
    # Return to main menu
    await show_main_menu(query, context, user_id, is_callback=True)

async def handle_back_to_regions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle back button to return to region selection"""
    query = update.callback_query
    if query is None:
        return
    
    await query.answer()
    
    # Show region selection again
    region_buttons = []
    for region in REGIONS.keys():
        user_count = len([uid for uid, reg in user_regions.items() if reg == region])
        region_buttons.append([InlineKeyboardButton(f"📍 {region} ({user_count} users)", callback_data=f"region_{region}")])
    
    message_text = (
        f"🗺️ **Welcome to TTK!**\n\n"
        f"📍 **Please select your delivery region first:**\n\n"
        f"This helps us send you location-specific updates and ensures you get notifications for your area only.\n\n"
        f"⬇️ **Choose your region:**"
    )
    
    await query.edit_message_text(
        message_text,
        reply_markup=InlineKeyboardMarkup(region_buttons),
        parse_mode="Markdown"
    )

async def show_region_selection(query, user_id):
    """Show region selection screen with instant visual feedback when selecting"""
    current_user_region = user_regions.get(user_id, "Not Set")
    
    region_buttons = []
    for region in REGIONS.keys():
        button_text = f"{'📍 ' if region == current_user_region else ''}{region}"
        region_buttons.append([InlineKeyboardButton(button_text, callback_data=f"select_region_{region}")])
    
    # Add "Done" button if region is already set, otherwise "Back to Settings"
    if current_user_region != "Not Set":
        region_buttons.append([InlineKeyboardButton("✅ Done", callback_data="change_region")])
    else:
        region_buttons.append([InlineKeyboardButton("🔙 Back to Settings", callback_data="change_region")])
    
    await safe_edit_or_replace_message(
        query,
        f"📍 **Select Your Region**\n\n"
        f"🎯 **Current:** {current_user_region}\n\n"
        f"**Choose your delivery area:**\n"
        f"• Get notifications for your area only\n"
        f"• Orders will show your region to drivers\n"
        f"• Location-specific updates and alerts",
        reply_markup=InlineKeyboardMarkup(region_buttons),
        parse_mode="Markdown"
    )

async def show_main_menu(update_or_query, context, user_id=None, is_callback=False):
    """Reusable function to show the media-enhanced main menu"""
    if user_id is None:
        user_id = update_or_query.effective_user.id
    
    # Check verification status using centralized helper - block ALL access until verified
    is_verified, verification_data, _ = check_verified_or_redirect(user_id)
    if not is_verified:
        message_text, keyboard = verification_data
        if is_callback:
            await update_or_query.edit_message_text(
                message_text,
                reply_markup=keyboard,
                parse_mode="Markdown"
            )
        else:
            await update_or_query.message.reply_text(
                message_text,
                reply_markup=keyboard,
                parse_mode="Markdown"
            )
        return
    
    # Ensure user_addresses is properly initialized for this user
    if user_id not in user_addresses:
        user_addresses[user_id] = []
    
    # Check if user has a region set - if not, force region selection first
    if user_id not in user_regions:
        # Show region selection before allowing menu access
        region_buttons = []
        for region in REGIONS.keys():
            user_count = len([uid for uid, reg in user_regions.items() if reg == region])
            region_buttons.append([InlineKeyboardButton(f"📍 {region} ({user_count} users)", callback_data=f"region_{region}")])
        
        message_text = (
            f"🗺️ **Welcome to TTK!**\n\n"
            f"📍 **Please select your delivery region first:**\n\n"
            f"This helps us send you location-specific updates and ensures you get notifications for your area only.\n\n"
            f"⬇️ **Choose your region:**"
        )
        
        if is_callback:
            await safe_edit_or_replace_message(
                update_or_query,
                message_text,
                reply_markup=InlineKeyboardMarkup(region_buttons),
                parse_mode="Markdown"
            )
        else:
            await update_or_query.message.reply_text(
                message_text,
                reply_markup=InlineKeyboardMarkup(region_buttons),
                parse_mode="Markdown"
            )
        return
    
    # User has region set, show normal menu
    count = user_purchase_count.get(user_id, 0)
    has_hidden_access = user_id in hidden_unlocked
    
    cart_items = len(user_cart.get(user_id, {}))
    cart_text = f"🛒 Cart ({cart_items})" if cart_items > 0 else "🛒 Cart"
    
    # Get user's spin count for display
    spin_count = get_user_spin_count(user_id)
    spin_text = f"🎡 Spin Wheel ({spin_count})" if spin_count > 0 else "🎡 Spin Wheel"

    menu_buttons = [
        [InlineKeyboardButton("🛍️ Browse Products", callback_data="browse_products")],
        [InlineKeyboardButton(cart_text, callback_data="view_cart"),
         InlineKeyboardButton("⚡ Quick Order", callback_data="quick_order")],
        [InlineKeyboardButton(spin_text, callback_data="spin_wheel")],
        [InlineKeyboardButton("📋 My Orders", callback_data="view_orders"),
         InlineKeyboardButton("🏠 Addresses", callback_data="saved_addresses")],
        [InlineKeyboardButton("📍 Notifications", callback_data="change_region"),
         InlineKeyboardButton("🎁 Referrals", callback_data="invite_friends")]
    ]

    # Add unlock/exclusive menu button
    is_admin = user_id in ADMIN_USER_IDS
    if not has_hidden_access:
        if is_admin or count >= 2:
            menu_buttons.append([InlineKeyboardButton("🔓 Unlock Exclusive Menu", callback_data="unlock_menu")])
        else:
            menu_buttons.append([InlineKeyboardButton("🔒 Exclusive Menu (2+ orders needed)", callback_data="locked_menu")])
    else:
        menu_buttons.append([InlineKeyboardButton("Hidden Menu Unlocked 🔓", callback_data="exclusive_menu")])

    # Create regional banner with current serving area and user's region
    user_region = user_regions.get(user_id, "Unknown")
    
    # Enhanced regional banner with location tracking info - with direct variable access
    try:
        # Direct access to location module variables with safe fallbacks
        global is_shop_open, is_sale_active
        
        # Ensure variables are initialized and handle "Not Set" case properly
        current_region = bot.location.current_serving_region if bot.location.current_serving_region != "Not Set" else "North Philly"
        shop_open = is_shop_open if 'is_shop_open' in globals() else True
        sale_active = is_sale_active if 'is_sale_active' in globals() else False
        
        regional_banner = f"🚛💨 Shop is currently in the\n*{current_region}* 📍Area\n🔔 Your alerts: {user_region}"
        
        # Add shop status banner
        if not shop_open:
            regional_banner += "\n\n🔴🔴🔴 *SHOP TEMPORARILY CLOSED* 🔴🔴🔴\n🔍 Browse only - ordering disabled"
        
        # Add fire sale banner if active
        if sale_active:
            regional_banner += "\n\n🔥🔥*FIRE SALE ACTIVE*🔥🔥\n🔥🔥*FOR ALL ITEMS* 🏷️🔥🔥"
            
    except Exception as e:
        # Fallback to simple banner if there's any error
        print(f"⚠️ Banner construction error: {e}")
        regional_banner = f"📍 *Your Region: {user_region}*"
    
    # Construct the full menu message
    menu_message = f"{regional_banner}\n\n"
    
    # Add daily announcement if active
    global daily_announcements
    if daily_announcements.get('enabled', False):
        announcement_msg = daily_announcements.get('message', '')
        menu_message += f"📢 *DAILY ANNOUNCEMENT*\n{announcement_msg}\n\n"
    
    menu_message += "🏪 *TTK Menu - Main Menu*"
    
    # Send menu with optional media (new file upload system or legacy URL)
    global menu_image_url, menu_media
    media_sent = False
    
    # Try new file upload system first
    if menu_media:
        try:
            file_id = menu_media['file_id']
            media_type = menu_media['type']
            
            # Send media using appropriate method based on type and context
            if is_callback:
                # For callback queries, delete old message and send new media
                await update_or_query.message.delete()
                if media_type == "photo":
                    await context.bot.send_photo(
                        chat_id=update_or_query.message.chat_id,
                        photo=file_id,
                        caption=menu_message,
                        reply_markup=InlineKeyboardMarkup(menu_buttons),
                        parse_mode="Markdown"
                    )
                elif media_type == "animation":
                    await context.bot.send_animation(
                        chat_id=update_or_query.message.chat_id,
                        animation=file_id,
                        caption=menu_message,
                        reply_markup=InlineKeyboardMarkup(menu_buttons),
                        parse_mode="Markdown"
                    )
                elif media_type == "video":
                    await context.bot.send_video(
                        chat_id=update_or_query.message.chat_id,
                        video=file_id,
                        caption=menu_message,
                        reply_markup=InlineKeyboardMarkup(menu_buttons),
                        parse_mode="Markdown"
                    )
            else:
                # For direct messages, reply normally
                if media_type == "photo":
                    await update_or_query.message.reply_photo(
                        photo=file_id,
                        caption=menu_message,
                        reply_markup=InlineKeyboardMarkup(menu_buttons),
                        parse_mode="Markdown"
                    )
                elif media_type == "animation":
                    await update_or_query.message.reply_animation(
                        animation=file_id,
                        caption=menu_message,
                        reply_markup=InlineKeyboardMarkup(menu_buttons),
                        parse_mode="Markdown"
                    )
                elif media_type == "video":
                    await update_or_query.message.reply_video(
                        video=file_id,
                        caption=menu_message,
                        reply_markup=InlineKeyboardMarkup(menu_buttons),
                    parse_mode="Markdown"
                )
            
            media_sent = True
            print(f"✅ Menu {media_type} sent successfully using file_id")
            
        except Exception as e:
            print(f"⚠️ Failed to send menu media (file_id): {e}")
            # Will fall back to legacy URL or text-only
            
    # Fallback to legacy URL system if new media failed or doesn't exist
    if not media_sent and menu_image_url:
        try:
            if is_callback:
                # For callback queries, delete old message and send new photo
                await update_or_query.message.delete()
                await context.bot.send_photo(
                    chat_id=update_or_query.message.chat_id,
                    photo=menu_image_url,
                    caption=menu_message,
                    reply_markup=InlineKeyboardMarkup(menu_buttons),
                    parse_mode="Markdown"
                )
            else:
                # For direct messages, reply normally
                await update_or_query.message.reply_photo(
                    photo=menu_image_url,
                    caption=menu_message,
                    reply_markup=InlineKeyboardMarkup(menu_buttons),
                    parse_mode="Markdown"
                )
            media_sent = True
            print(f"✅ Menu image sent using legacy URL")
        except Exception as e:
            print(f"⚠️ Failed to send menu image (URL: {menu_image_url}): {e}")
            # Will fall back to text-only
    
    # Final fallback: text-only menu
    if not media_sent:
        if is_callback:
            await safe_edit_or_replace_message(
                update_or_query,
                menu_message,
                reply_markup=InlineKeyboardMarkup(menu_buttons),
                parse_mode="Markdown"
            )
        else:
            await update_or_query.message.reply_text(
                menu_message,
                reply_markup=InlineKeyboardMarkup(menu_buttons),
                parse_mode="Markdown"
            )

async def menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Menu command handler - shows media-enhanced main menu"""
    user_id = update.effective_user.id
    user_first_name = update.effective_user.first_name
    
    # Check verification status using centralized helper
    is_verified, verification_data, _ = check_verified_or_redirect(user_id, user_first_name)
    if not is_verified:
        message_text, keyboard = verification_data
        await update.message.reply_text(
            message_text,
            reply_markup=keyboard,
            parse_mode="Markdown"
        )
        return
    
    # Original behavior for verified users
    await show_main_menu(update, context)

async def handle_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global fallback_products
    
    query = update.callback_query
    if query is None:
        return
    
    await query.answer()
    
    # Update user name data if they're verified
    user_id = query.from_user.id
    if user_id in verified_users:
        update_user_name_from_interaction(user_id, query.from_user)
    data = query.data
    user_id = query.from_user.id
    
    # Check verification status first - CRITICAL security check
    is_verified, verification_data, _ = check_verified_or_redirect(user_id)
    if not is_verified:
        message_text, keyboard = verification_data
        await query.edit_message_text(
            message_text,
            reply_markup=keyboard,
            parse_mode="Markdown"
        )
        return
    
    # Cache products data for this callback to avoid redundant fetching
    cached_products_data = None
    
    def get_cached_products():
        nonlocal cached_products_data
        if cached_products_data is None:
            # Use fallback products
            cached_products_data = get_products_for_user(user_id)
        return cached_products_data
    
    # Debug: Log all callback data to identify issues
    print(f"🔍 CALLBACK DEBUG: User {user_id} clicked button with data: '{data}'")
    
    
    # Handle add_address directly at the top to avoid conflicts
    if data == "add_address":
        address_input_state[user_id] = {
            'step': 'name',
            'editing_index': None,
            'temp_data': {}
        }
        
        buttons = [[InlineKeyboardButton("❌ Cancel", callback_data="saved_addresses")]]
        
        await query.edit_message_text(
            f"➕ **Add New Address**\n\n"
            f"📝 **Step 1:** Enter a name for this address\n\n"
            f"Examples: `Home`, `Work`, `Mom's House`, `Gym`\n\n"
            f"💬 Type your response below:",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
        return

    if data == "spin_wheel":
        # Show spin wheel interface
        # (Already answered query at line 5353 for instant feedback)
        user_id = query.from_user.id
        spin_count = get_user_spin_count(user_id)
        can_spin_now, spin_status = can_spin(user_id)
        
        # Get last prize for display
        last_prize = get_last_spin_prize(user_id)
        last_prize_text = format_last_prize_display(last_prize)
        
        if spin_count == 0:
            message = (
                f"🎡 **Spin Wheel**\n\n"
                f"🎯 **You have 0 spins available**\n\n"
                f"💡 **How to earn spins:**\n"
                f"• $30-39 order = 1 spin\n"
                f"• $40-64 order = 2 spins\n"
                f"• $65-99 order = 3 spins\n"
                f"• $100+ order = 4 spins\n"
                f"• Quarter Pound (🍔) = 5 spins\n\n"
                f"🎁 Place an order to earn your first spin!"
                f"{last_prize_text}"
            )
            buttons = [[InlineKeyboardButton("🛍️ Browse Products", callback_data="browse_products")],
                       [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]]
        elif not can_spin_now:
            message = (
                f"🎡 **Spin Wheel**\n\n"
                f"🎯 **Spins Available:** {spin_count}\n\n"
                f"⏳ **{spin_status}**\n\n"
                f"You can spin once every 24 hours. Your next spin will be available after the cooldown period.\n\n"
                f"💡 Keep earning more spins by placing orders!"
                f"{last_prize_text}"
            )
            buttons = [[InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]]
        else:
            message = (
                f"🎡 **Spin Wheel**\n\n"
                f"🎯 **Spins Available:** {spin_count}\n\n"
                f"✨ **Ready to spin!**\n\n"
                f"🏆 **Prizes:**\n"
                f"🟡 Legendary (2%): 5⭐ 8th\n"
                f"🟣 Epic (3% each): 4⭐ 8th or $8 off\n"
                f"🔵 Rare (5% each): 3⭐ 8th or 2 Pre-Rolls\n"
                f"🟢 Uncommon (10% each): $5 off or 1 Pre-Roll\n"
                f"⚪ Common (62%): Better luck next time\n\n"
                f"🎰 Tap the button below to spin!"
                f"{last_prize_text}"
            )
            buttons = [[InlineKeyboardButton("🎰 SPIN NOW!", callback_data="do_spin")],
                       [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]]
        
        await safe_edit_or_replace_message(
            query,
            message,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
        return

    if data == "do_spin":
        # Process the actual spin
        user_id = query.from_user.id
        print(f"🎰 DEBUG: User {user_id} initiated spin")
        
        can_spin_now, spin_status = can_spin(user_id)
        print(f"🎰 DEBUG: Can spin? {can_spin_now}, Status: {spin_status}")
        
        if not can_spin_now:
            print(f"🎰 DEBUG: Spin blocked - {spin_status}")
            await query.answer(f"❌ {spin_status}", show_alert=True)
            return
        
        # Use a spin
        print(f"🎰 DEBUG: Attempting to use spin for user {user_id}")
        if not use_spin(user_id):
            print(f"🎰 DEBUG: Failed to use spin")
            await query.answer("❌ Error using spin. Please try again.", show_alert=True)
            return
        
        print(f"🎰 DEBUG: Spin used successfully, generating prize...")
        
        # Check if this is the user's first spin
        first_spin = is_first_spin(user_id)
        
        # Delete the media message and send text-only animation
        try:
            await query.message.delete()
            print(f"🎰 DEBUG: Deleted media message for animation")
        except:
            pass
        
        # Show spinning animation (4 seconds total)
        spin_frames = [
            "🎡 **SPINNING...**\n\n🎰 ●○○○○○○○",
            "🎡 **SPINNING...**\n\n🎰 ○●○○○○○○",
            "🎡 **SPINNING...**\n\n🎰 ○○●○○○○○",
            "🎡 **SPINNING...**\n\n🎰 ○○○●○○○○",
            "🎡 **SPINNING...**\n\n🎰 ○○○○●○○○",
            "🎡 **SPINNING...**\n\n🎰 ○○○○○●○○",
            "🎡 **SPINNING...**\n\n🎰 ○○○○○○●○",
            "🎡 **SPINNING...**\n\n🎰 ○○○○○○○●",
        ]
        
        # Send initial animation message
        animation_msg = await query.message.reply_text(spin_frames[0], parse_mode="Markdown")
        print(f"🎰 DEBUG: Sent initial animation frame")
        
        # Animate spinning for 4 seconds  
        import asyncio as async_module  # Local import to avoid scope issues
        for i in range(1, len(spin_frames)):
            try:
                await async_module.sleep(0.5)  # 8 frames x 0.5s = 4 seconds
                await animation_msg.edit_text(spin_frames[i], parse_mode="Markdown")
                print(f"🎰 DEBUG: Frame {i+1}/8 displayed")
            except Exception as e:
                print(f"🎰 Animation frame {i+1} failed: {e}")
                pass
        
        # Get prize (rigging ALWAYS overrides everything, including first spin bonus)
        if is_spin_rigging_enabled():
            # Rigging is ON - force loss regardless of first spin status
            prize = {"type": "none", "value": "better_luck", "rarity": "common", "weight": 200}
            print(f"🎲 RIGGED: Forced loss (rigging overrides first-spin bonus)")
        elif first_spin:
            # First spin bonus (only when rigging is OFF)
            prize = get_first_spin_prize()
            print(f"🎰 First spin bonus - guaranteed good prize")
        else:
            # Normal random prize
            prize = get_random_prize()
        print(f"🎰 DEBUG: Prize generated - Type: {prize['type']}, Rarity: {prize['rarity']}, Value: {prize.get('value', 'N/A')}")
        
        # Save prize to database
        save_prize(user_id, prize)
        print(f"🎰 DEBUG: Prize saved to database")
        
        # Mark first spin bonus as received (permanent flag to prevent abuse)
        if first_spin:
            mark_first_spin_bonus_received(user_id)
            print(f"🎰 DEBUG: First spin bonus permanently marked - user cannot abuse after republish")
        
        # Notify admins if user won a prize (not a "none" result)
        if prize["type"] != "none":
            # Escape special characters for Markdown
            user_first_name = query.from_user.first_name.replace('_', '\\_').replace('*', '\\*').replace('[', '\\[').replace('`', '\\`')
            username = (query.from_user.username or "N/A").replace('_', '\\_').replace('*', '\\*').replace('[', '\\[').replace('`', '\\`')
            
            # Build prize description for admin notification
            if prize["type"] == "discount":
                prize_description = f"${prize['value']} OFF discount"
            elif prize["type"] == "product":
                if prize["value"] == "5star_8th":
                    prize_description = "5⭐ 8th"
                elif prize["value"] == "4star_8th":
                    prize_description = "4⭐ 8th"
                elif prize["value"] == "3star_8th":
                    prize_description = "3⭐ 8th"
                elif prize["value"] == "2_prerolls":
                    prize_description = "2 Pre-Rolls"
                elif prize["value"] == "1_preroll":
                    prize_description = "1 Pre-Roll"
                else:
                    prize_description = "Mystery Prize"
            else:
                prize_description = "Unknown Prize"
            
            # Rarity emoji
            rarity_emoji = {
                "legendary": "🟡",
                "epic": "🟣",
                "rare": "🔵",
                "uncommon": "🟢",
                "common": "⚪"
            }
            rarity_display = f"{rarity_emoji.get(prize['rarity'], '⚪')} {prize['rarity'].upper()}"
            
            admin_message = (
                f"🎰 **SPIN WHEEL WIN!** 🎰\n\n"
                f"👤 Player: {user_first_name} (@{username})\n"
                f"🆔 User ID: `{user_id}`\n\n"
                f"🎁 **Prize:** {prize_description}\n"
                f"⭐ **Rarity:** {rarity_display}\n\n"
                f"⏰ Won at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            )
            
            # Send notification to all admins
            for admin_id in ADMIN_USER_IDS:
                try:
                    await context.bot.send_message(
                        chat_id=admin_id,
                        text=admin_message,
                        parse_mode="Markdown"
                    )
                    print(f"✅ Admin prize notification sent to {admin_id}")
                except Exception as e:
                    print(f"❌ Failed to send prize notification to admin {admin_id}: {e}")
        
        # Determine prize message and action
        prize_emoji = {
            "legendary": "🏆",
            "epic": "💜",
            "rare": "💎",
            "uncommon": "💚",
            "common": "⚪"
        }
        
        emoji = prize_emoji.get(prize["rarity"], "🎁")
        
        if prize["type"] == "none":
            print(f"🎰 DEBUG: No prize won (common result)")
            result_message = (
                f"🎡 **Spin Result**\n\n"
                f"😔 **Better luck next time!**\n\n"
                f"You didn't win this time, but keep spinning!\n\n"
                f"🎯 **Remaining spins:** {get_user_spin_count(user_id)}\n"
                f"⏳ **Next spin:** 24 hours from now"
            )
            buttons = [[InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]]
        
        elif prize["type"] == "discount":
            discount_amount = prize["value"]
            print(f"🎰 DEBUG: Discount prize won - ${discount_amount} off")
            
            # Celebration based on rarity
            if prize["rarity"] == "legendary":
                celebration = "🎊🎉🏆 LEGENDARY WIN! 🏆🎉🎊"
            elif prize["rarity"] == "epic":
                celebration = "✨💜🎉 EPIC WIN! 🎉💜✨"
            elif prize["rarity"] == "rare":
                celebration = "🎁💙💎 RARE WIN! 💎💙🎁"
            elif prize["rarity"] == "uncommon":
                celebration = "👍🟢 Nice Win! 🟢👍"
            elif prize["rarity"] == "common":
                celebration = "🎁 You Won! 🎁"
            else:
                celebration = "🎁 You Won! 🎁"
            
            result_message = (
                f"🎡 **Spin Result**\n\n"
                f"{celebration}\n\n"
                f"{emoji} **${discount_amount} OFF!**\n\n"
                f"✨ **Auto-Applied to Your Cart!**\n"
                f"⏰ Valid for 24 hours\n\n"
                f"Your discount will automatically apply when you checkout.\n"
                f"Just add items to your cart and the discount will show!\n\n"
                f"🎯 **Remaining spins:** {get_user_spin_count(user_id)}\n"
                f"⏳ **Next spin:** 24 hours from now"
            )
            buttons = [
                [InlineKeyboardButton("🛍️ Shop Now", callback_data="browse_products")],
                [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
            ]
        
        elif prize["type"] == "product":
            # Auto-add product to cart
            prize_value = prize["value"]
            print(f"🎰 DEBUG: Product prize won - {prize_value}")
            
            if prize_value == "5star_8th":
                prize_name = "5⭐ 8th"
                prize_desc = "5-star quality 8th"
            elif prize_value == "4star_8th":
                prize_name = "4⭐ 8th"
                prize_desc = "4-star quality 8th"
            elif prize_value == "3star_8th":
                prize_name = "3⭐ 8th"
                prize_desc = "3-star quality 8th"
            elif prize_value == "2_prerolls":
                prize_name = "2 Pre-Rolls"
                prize_desc = "2 premium pre-rolls"
            elif prize_value == "1_preroll":
                prize_name = "1 Pre-Roll"
                prize_desc = "1 premium pre-roll"
            else:
                prize_name = "Mystery Prize"
                prize_desc = "Special prize"
            
            # Add prize voucher to cart (to be selected/redeemed later)
            if user_id not in user_cart:
                user_cart[user_id] = []
            
            user_cart[user_id].append({
                'name': f"🎁 PRIZE: {prize_name}",
                'original_name': f"🎁 PRIZE: {prize_name}",
                'quantity': '1x',
                'price': 0,
                'is_prize': True,
                'prize_expires': (datetime.now() + timedelta(hours=24)).isoformat()
            })
            
            print(f"🎰 DEBUG: Prize '{prize_name}' added to cart for user {user_id}")
            
            # Celebration based on rarity
            if prize["rarity"] == "legendary":
                celebration = "🎊🎉🏆 LEGENDARY WIN! 🏆🎉🎊"
            elif prize["rarity"] == "epic":
                celebration = "✨💜🎉 EPIC PRIZE! 🎉💜✨"
            elif prize["rarity"] == "rare":
                celebration = "🎁💙💎 RARE WIN! 💎💙🎁"
            elif prize["rarity"] == "uncommon":
                celebration = "👍🟢 Nice! Uncommon Prize! 🟢👍"
            else:
                celebration = "🎁 You Won! 🎁"
            
            result_message = (
                f"{celebration}\n\n"
                f"{emoji} **{prize_name}!** → Added to cart ✓\n\n"
                f"⚠️ **Order within 24 hours or lose this prize forever!**\n\n"
                f"{get_user_spin_count(user_id)} spins left • Next spin: 24 hrs"
            )
            buttons = [
                [InlineKeyboardButton("🛒 View Cart", callback_data="view_cart")],
                [InlineKeyboardButton("🛍️ Add More Items", callback_data="browse_products")],
                [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
            ]
        
        print(f"🎰 DEBUG: Sending spin result message to user {user_id}")
        
        # Delete animation message and send result with media
        try:
            await animation_msg.delete()
        except:
            pass
        
        # Send result message with media (use global menu_media or menu_image_url)
        global menu_media, menu_image_url
        media_sent = False
        
        # Try sending with menu_media file_id first
        if menu_media:
            try:
                file_id = menu_media['file_id']
                media_type = menu_media['type']
                
                if media_type == "photo":
                    await context.bot.send_photo(
                        chat_id=query.message.chat_id,
                        photo=file_id,
                        caption=result_message,
                        reply_markup=InlineKeyboardMarkup(buttons),
                        parse_mode="Markdown"
                    )
                    media_sent = True
            except Exception as e:
                print(f"⚠️ Failed to send result with menu_media: {e}")
        
        # Fallback to menu_image_url
        if not media_sent and menu_image_url:
            try:
                await context.bot.send_photo(
                    chat_id=query.message.chat_id,
                    photo=menu_image_url,
                    caption=result_message,
                    reply_markup=InlineKeyboardMarkup(buttons),
                    parse_mode="Markdown"
                )
                media_sent = True
            except Exception as e:
                print(f"⚠️ Failed to send result with menu_image_url: {e}")
        
        # Final fallback: text-only
        if not media_sent:
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=result_message,
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="Markdown"
            )
        
        print(f"🎰 DEBUG: Spin result message sent successfully")
        return

    if data == "browse_products":
        await query.answer()
        # Get products with proper user-based filtering
        user_id = query.from_user.id
        products_data = get_products_for_user(user_id)
        
        if products_data:
            category_buttons = []
            for category in products_data.keys():
                if category != "🔒 Exclusive Menu":  # Regular categories only
                    category_buttons.append([InlineKeyboardButton(f"{category}", callback_data=f"category_{category}")])
            
            category_buttons.append([InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")])
            
            await safe_edit_or_replace_message(
                query,
                "🛍️ *Product Categories*\n\nSelect a category to browse:",
                reply_markup=InlineKeyboardMarkup(category_buttons),
                parse_mode="Markdown"
            )
        else:
            await query.edit_message_text("❌ No products available at the moment.")

    elif data.startswith("category_"):
        await query.answer()
        category = data.replace("category_", "")
        user_id = query.from_user.id
        products_data = get_products_for_user(user_id)
        
        
        if category in products_data:
            items = products_data[category][:10]  # Limit to 10 items per page
            product_buttons = []
            
            # Special handling for combo deals - use template-based system with visibility controls
            if category == "🎉 Combo Deals" or category == "🎮 Create Combo":
                # Use the template-based combo menu with proper visibility controls
                combo_text, combo_markup = show_interactive_combo_menu(user_id)
                await safe_edit_or_replace_message(
                    query,
                    combo_text,
                    reply_markup=combo_markup,
                    parse_mode="Markdown"
                )
                return
            else:
                # Regular product handling
                for i, item in enumerate(items):
                    # Extract star count from grade field for display
                    star_prefix = ""
                    if item.get('grade'):
                        star_count = item['grade'].count('⭐') if isinstance(item.get('grade'), str) else 0
                        if star_count > 0:
                            star_prefix = f"{star_count}⭐️ "
                    
                    # Check if product is disabled
                    if item.get('disabled', False):
                        button_text = f"❌ OUT OF STOCK - {star_prefix}{item['name']}"
                    else:
                        button_text = f"{star_prefix}{item['name']}"
                    
                    if len(button_text) > 60:  # Telegram button text limit
                        button_text = f"{button_text[:57]}..."
                    
                    product_buttons.append([InlineKeyboardButton(
                        button_text, 
                        callback_data=f"product_{category}_{i}"
                    )])
            
            product_buttons.append([InlineKeyboardButton("🔙 Back to Categories", callback_data="browse_products")])
            
            # Regular product category message
            message_text = f"🛒 *{category} Products*\n\nSelect a product for details:"
            
            # Handle media messages - send new message instead of edit if needed
            try:
                await query.edit_message_text(
                    message_text,
                    reply_markup=InlineKeyboardMarkup(product_buttons),
                    parse_mode="Markdown"
                )
            except Exception as e:
                if "There is no text in the message to edit" in str(e):
                    # Message has media, send new message instead
                    await context.bot.send_message(
                        chat_id=query.message.chat_id,
                        text=message_text,
                        reply_markup=InlineKeyboardMarkup(product_buttons),
                        parse_mode="Markdown"
                    )
                else:
                    raise e

    elif data.startswith("product_"):
        await query.answer()
        parts = data.split("_", 2)
        category = parts[1]
        index = int(parts[2])
        
        # Use fresh data to ensure updated descriptions show immediately
        products_data = get_products_for_user(user_id)
        if category in products_data and index < len(products_data[category]):
            item = products_data[category][index]
            
            product_text = f"*{item['original_name']}*\n"
            if item.get('short_description'):
                product_text += f"\n📝 {item['short_description']}\n"
            
            # Check if product is disabled
            if item.get('disabled', False):
                product_text += "\n❌ **OUT OF STOCK**\n\nThis product is temporarily unavailable. Please check back later or contact us for more information."
            else:
                product_text += "\nWould you like to add this to your cart?"
            
            # Get product type for enhanced quantity selection (use actual category instead of guessing from name)
            # Use the actual category the product is stored in, not a guess from the name
            if category == '🖊️ Carts':
                product_type = 'carts'
            elif category == '🌿 Flower':
                product_type = 'flower'
            elif category == '🍄 Shrooms':
                product_type = 'shrooms'
            elif category == '💊 Pills':
                product_type = 'pills'
            elif category == '🧪 Syrup':
                product_type = 'syrup'
            elif category == '🍫 Edibles':
                product_type = 'flower'  # Edibles use flower-like quantities
            elif category == '🚬 Pre-Rolls':
                product_type = 'prerolls'
            else:
                product_type = 'flower'  # Default
            
            # Get the raw product data to access prices
            product_prices = item.get('prices', [])
            
            # Only generate quantity buttons if product is not disabled
            if item.get('disabled', False):
                # For disabled products, only show back button
                buttons = [[InlineKeyboardButton("🔙 Back to Products", callback_data=f"category_{category}")]]
            else:
                # Generate enhanced quantity buttons with pricing for enabled products
                quantity_buttons = generate_quantity_buttons(product_type, item['name'], category, index, product_prices, item.get('grade'), item.get('disabled_quantities', []))
                quantity_buttons.append([InlineKeyboardButton("🔙 Back to Products", callback_data=f"category_{category}")])
                buttons = quantity_buttons
            
            # Check if product has photo or video
            if item.get('photo') or item.get('video'):
                try:
                    if item.get('video'):
                        # Send video with product details
                        await context.bot.send_video(
                            chat_id=query.message.chat_id,
                            video=item['video'],
                            caption=product_text,
                            reply_markup=InlineKeyboardMarkup(buttons),
                            parse_mode="Markdown"
                        )
                        # Delete the original message since we sent a new one with media
                        await query.delete_message()
                    elif item.get('photo'):
                        # Send photo with product details
                        await context.bot.send_photo(
                            chat_id=query.message.chat_id,
                            photo=item['photo'],
                            caption=product_text,
                            reply_markup=InlineKeyboardMarkup(buttons),
                            parse_mode="Markdown"
                        )
                        # Delete the original message since we sent a new one with media
                        await query.delete_message()
                    else:
                        # Just text if no media
                        await query.edit_message_text(
                            product_text,
                            reply_markup=InlineKeyboardMarkup(buttons),
                            parse_mode="Markdown"
                        )
                except Exception as e:
                    print(f"❌ Error sending media for {item['original_name']}: {e}")
                    # Fallback to text-only display
                    await query.edit_message_text(
                        product_text,
                        reply_markup=InlineKeyboardMarkup(buttons),
                        parse_mode="Markdown"
                    )
            else:
                # Text-only display
                await query.edit_message_text(
                    product_text,
                    reply_markup=InlineKeyboardMarkup(buttons),
                    parse_mode="Markdown"
                )

    # =================== NEW: Size-Based Combo Handlers (Phase 3) ===================
    elif data.startswith("combo_size_"):
        # Handle combo size selection (2, 3, or 4 items)
        combo_size = int(data.replace("combo_size_", ""))
        
        # Get available categories for selection (dynamic detection)
        products_data = get_cached_products()
        available_categories, exclusive_categories = get_available_categories_for_combos(user_id, is_admin=(user_id in ADMIN_USER_IDS))
        
        # Get discount amount based on combo size (from templates)
        discount_amount = 10  # Default for 2-item
        if combo_size == 3:
            discount_amount = 18
        elif combo_size == 4:
            discount_amount = 30
        
        # Initialize new combo session for size-based flow
        interactive_combo_sessions[user_id] = {
            "flow_type": "size_based",  # New flow type
            "combo_size": combo_size,
            "discount_amount": discount_amount,
            "selected_categories": [],  # Track selected categories (with duplicates allowed)
            "step": "select_categories",
            "selected_products": [],  # Track selected products
            "current_item": 0  # Track which item we're selecting
        }
        
        # Show category selection for first item
        category_buttons = []
        for category in available_categories:
            if category in products_data and products_data[category]:  # Only show categories with products
                category_buttons.append([InlineKeyboardButton(
                    f"{category} ({len(products_data[category])} items)", 
                    callback_data=f"combo_cat_0_{category}"  # 0 = first item selection
                )])
        
        category_buttons.append([InlineKeyboardButton("🔙 Back to Size Selection", callback_data="category_🎮 Create Combo")])
        
        await query.edit_message_text(
            f"🎮 **{combo_size}-Item Combo Builder**\n\n"
            f"🎯 **Step 2:** Select Category for Item 1/{combo_size}\n\n"
            f"Choose a category for your first item:\n\n"
            f"💰 **Your savings: ${discount_amount} off!**\n"
            f"🔄 **Duplicate categories allowed** (e.g., Flower + Flower)",
            reply_markup=InlineKeyboardMarkup(category_buttons),
            parse_mode="Markdown"
        )

    elif data.startswith("combo_cat_"):
        # Handle category selection for new size-based combo flow
        if user_id not in interactive_combo_sessions:
            await query.answer("❌ Combo session expired. Please start over.", show_alert=True)
            return
            
        session = interactive_combo_sessions[user_id]
        if session.get("flow_type") != "size_based":
            await query.answer("❌ Invalid session type.", show_alert=True)
            return
        
        # Parse callback data: combo_cat_{item_index}_{category}
        parts = data.replace("combo_cat_", "").split("_", 1)
        if len(parts) != 2:
            await query.answer("❌ Invalid category selection", show_alert=True)
            return
            
        item_index = int(parts[0])
        category = parts[1]
        
        # Add selected category to session
        session["selected_categories"].append(category)
        session["current_item"] = item_index + 1
        
        combo_size = session["combo_size"]
        
        # Check if we need more categories
        if len(session["selected_categories"]) < combo_size:
            # Show category selection for next item
            products_data = get_cached_products()
            available_categories = ['🌿 Flower', '🖊️ Carts', '🍄 Shrooms', '🧪 Syrup', '💊 Pills']
            
            category_buttons = []
            for cat in available_categories:
                if cat in products_data and products_data[cat]:
                    category_buttons.append([InlineKeyboardButton(
                        f"{cat} ({len(products_data[cat])} items)", 
                        callback_data=f"combo_cat_{item_index + 1}_{cat}"
                    )])
            
            category_buttons.append([InlineKeyboardButton("🔙 Back to Size Selection", callback_data="category_🎮 Create Combo")])
            
            # Show progress
            selected_so_far = " + ".join(session["selected_categories"])
            
            await query.edit_message_text(
                f"🎮 **{combo_size}-Item Combo Builder**\n\n"
                f"🎯 **Step 2:** Select Category for Item {item_index + 2}/{combo_size}\n\n"
                f"✅ **Selected so far:** {selected_so_far}\n\n"
                f"Choose a category for your next item:\n\n"
                f"💰 **Your savings: ${session['discount_amount']} off!**\n"
                f"🔄 **Duplicate categories allowed**",
                reply_markup=InlineKeyboardMarkup(category_buttons),
                parse_mode="Markdown"
            )
        else:
            # All categories selected, now check star tier eligibility
            await check_star_tier_eligibility(query, user_id, session)

    elif data.startswith("combo_product_"):
        # Handle product selection for new size-based combo flow
        if user_id not in interactive_combo_sessions:
            await query.answer("❌ Combo session expired. Please start over.", show_alert=True)
            return
            
        session = interactive_combo_sessions[user_id]
        if session.get("flow_type") != "size_based":
            await query.answer("❌ Invalid session type.", show_alert=True)
            return
        
        # Parse callback data: combo_product_{category}_{index}
        remaining = data.replace("combo_product_", "")
        parts = remaining.rsplit("_", 1)  # Split from right to properly separate category from index
        if len(parts) != 2:
            await query.answer("❌ Invalid product selection", show_alert=True)
            return
            
        category = parts[0]
        try:
            product_index = int(parts[1])
        except ValueError:
            await query.answer("❌ Invalid product index", show_alert=True)
            return
        
        # Get products data and validate selection
        products_data = get_products_for_user(user_id)
        category_products = products_data.get(category, [])
        
        if product_index >= len(category_products):
            await query.answer("❌ Product not found", show_alert=True)
            return
            
        selected_product = category_products[product_index]
        
        # Show quantity selection for this product
        product_type = get_product_type(category)
        quantity_buttons = generate_quantity_buttons(
            product_type, 
            selected_product["name"], 
            category, 
            product_index, 
            selected_product.get('prices', []), 
            selected_product.get('grade'),
            selected_product.get('disabled_quantities', [])
        )
        
        # Convert quantity buttons to combo-specific callbacks
        combo_quantity_buttons = []
        for button_row in quantity_buttons:
            new_row = []
            for button in button_row:
                if button.callback_data.startswith("qty_"):
                    # Convert to combo quantity callback
                    new_callback = button.callback_data.replace("qty_", f"combo_qty_size_based_{category}_{product_index}_")
                    new_row.append(InlineKeyboardButton(button.text, callback_data=new_callback))
                else:
                    new_row.append(button)
            combo_quantity_buttons.append(new_row)
        
        # Add back button
        combo_quantity_buttons.append([InlineKeyboardButton("🔙 Back to Products", callback_data="combo_back_to_products")])
        
        await query.edit_message_text(
            f"🎮 **Combo Product Selection**\n\n"
            f"✅ **Selected:** {selected_product.get('original_name', selected_product['name'])}\n"
            f"📦 **Category:** {category}\n\n"
            f"Choose your quantity:",
            reply_markup=InlineKeyboardMarkup(combo_quantity_buttons),
            parse_mode="Markdown"
        )

    elif data.startswith("combo_qty_size_based_"):
        # Handle quantity selection for size-based combo
        if user_id not in interactive_combo_sessions:
            await query.answer("❌ Combo session expired. Please start over.", show_alert=True)
            return
            
        session = interactive_combo_sessions[user_id]
        if session.get("flow_type") != "size_based":
            await query.answer("❌ Invalid session type.", show_alert=True)
            return
        
        # Parse quantity data: combo_qty_size_based_{category}_{product_index}_{quantity_type}
        remaining = data.replace("combo_qty_size_based_", "")
        
        # First, split from the right to get the quantity_type
        parts_qty = remaining.rsplit("_", 1)
        if len(parts_qty) != 2:
            await query.answer("❌ Invalid quantity selection format", show_alert=True)
            return
            
        quantity_type = parts_qty[1]
        remaining_without_qty = parts_qty[0]
        
        # Now split from the right again to get the product_index
        parts_idx = remaining_without_qty.rsplit("_", 1)
        if len(parts_idx) != 2:
            await query.answer("❌ Invalid quantity selection format", show_alert=True)
            return
            
        category = parts_idx[0]
        try:
            product_index = int(parts_idx[1])
        except ValueError:
            await query.answer("❌ Invalid product index", show_alert=True)
            return
        
        # Get product data
        products_data = get_products_for_user(user_id)
        category_products = products_data.get(category, [])
        
        if product_index >= len(category_products):
            await query.answer("❌ Product not found", show_alert=True)
            return
            
        selected_product = category_products[product_index]
        
        # Get quantity display text
        quantity_display = get_quantity_display_text(quantity_type, category)
        
        # Add to session
        session["selected_products"].append({
            "name": selected_product.get('original_name', selected_product['name']),
            "category": category,
            "product_data": selected_product,
            "quantity_type": quantity_type,
            "quantity_display": quantity_display
        })
        
        # Move to next product or finalize
        session["current_product_index"] += 1
        
        if len(session["selected_products"]) < session["combo_size"]:
            # Continue to next product selection
            await show_category_products_for_combo(query, user_id, session, products_data)
        else:
            # All products selected - show final summary
            await finalize_combo_selection(query, user_id, session)

    elif data == "combo_back_to_products":
        # Handle going back to product selection
        if user_id not in interactive_combo_sessions:
            await query.answer("❌ Combo session expired. Please start over.", show_alert=True)
            return
            
        session = interactive_combo_sessions[user_id]
        if session.get("flow_type") != "size_based":
            await query.answer("❌ Invalid session type.", show_alert=True)
            return
        
        # Go back to current product selection
        products_data = get_products_for_user(user_id)
        await show_category_products_for_combo(query, user_id, session, products_data)

    elif data == "finalize_size_based_combo":
        # Handle finalizing the size-based combo and adding to cart
        if user_id not in interactive_combo_sessions:
            await query.answer("❌ Combo session expired. Please start over.", show_alert=True)
            return
            
        session = interactive_combo_sessions[user_id]
        if session.get("flow_type") != "size_based":
            await query.answer("❌ Invalid session type.", show_alert=True)
            return
        
        selected_products = session.get("selected_products", [])
        combo_size = session["combo_size"]
        discount_amount = session["discount_amount"]
        
        if len(selected_products) != combo_size:
            await query.answer("❌ Combo incomplete. Please try again.", show_alert=True)
            return
        
        # Critical re-validation: Check if any combo components are now disabled
        for i, product in enumerate(selected_products):
            if not ensure_product_available(product["product_data"], f"size-based combo finalization (item {i+1})"):
                await query.answer(f"❌ Product '{product['name']}' is now out of stock! Please restart combo selection.", show_alert=True)
                del interactive_combo_sessions[user_id]
                return
        
        # Calculate total regular price
        total_regular = 0
        combo_items = []
        
        for product in selected_products:
            price = get_canonical_price(product["product_data"], product["quantity_type"], product["category"])
            if price is None:
                # get_canonical_price returns None for disabled products - this is a backup check
                await query.answer(f"❌ Product '{product['name']}' is unavailable! Please restart combo selection.", show_alert=True)
                del interactive_combo_sessions[user_id]
                return
            elif price:
                total_regular += price
            else:
                total_regular += 50  # Fallback price for pricing errors
            
            # Build cart item
            combo_items.append({
                "name": product["name"],
                "category": product["category"], 
                "quantity": product["quantity_display"],
                "price": price if price else 50
            })
        
        # Apply discount
        combo_price = max(1, int(total_regular - discount_amount))
        savings = total_regular - combo_price
        
        # Add combo to cart
        if user_id not in user_cart:
            user_cart[user_id] = []
        
        combo_name = f"{combo_size}-Item Combo"
        user_cart[user_id].append({
            "name": combo_name,
            "price": combo_price,
            "original_price": total_regular,
            "savings": savings,
            "items": combo_items,
            "is_combo": True,
            "combo_type": "size_based"
        })
        
        # Clear session
        del interactive_combo_sessions[user_id]
        
        await query.edit_message_text(
            f"✅ **Combo Added to Cart!**\n\n"
            f"🎮 **{combo_name}**\n"
            f"💰 **Price:** ${combo_price} (was ${total_regular})\n"
            f"💰 **You Saved:** ${savings}!\n\n"
            f"📦 **Items:**\n" + 
            "\n".join([f"├ {item['name']} ({item['quantity']})" for item in combo_items]) +
            f"\n\n🛒 **Cart total:** {len(user_cart[user_id])} items",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🛒 View Cart", callback_data="view_cart")],
                [InlineKeyboardButton("🎮 Create Another Combo", callback_data="category_🎮 Create Combo")],
                [InlineKeyboardButton("🛍️ Browse Products", callback_data="browse_products")],
                [InlineKeyboardButton("🔙 Main Menu", callback_data="back_to_menu")]
            ]),
            parse_mode="Markdown"
        )
        
        await query.answer(f"✅ {combo_name} added to cart!", show_alert=False)

    # =================== Combo Deals Handler ===================
    elif data.startswith("combo_") and not data.startswith("combo_template_") and not data.startswith("combo_size_") and not data.startswith("combo_cat_") and not data.startswith("combo_product_") and not data.startswith("combo_qty_") and not data.startswith("combo_back_") and not data.startswith("combo_first_product_") and not data.startswith("combo_first_qty_") and not data.startswith("combo_second_product_") and not data.startswith("combo_second_qty_") and not data.startswith("combo_select_first_") and not data.startswith("combo_select_second_"):
        await query.answer()
        # Handle clicking on combo deals from "🎉 Combo Deals" category
        try:
            combo_index = int(data.replace("combo_", ""))
            
            # Get admin templates
            admin_templates = [t for t in combo_templates if t.get('created_by', 'admin') != 'system' and t.get('enabled', True)]
            
            if combo_index < 0 or combo_index >= len(admin_templates):
                await query.answer("❌ Combo deal not found. Please try again.", show_alert=True)
                return
                
            template = admin_templates[combo_index]
            template_id = template['id']
            
            # Handle template-based combo directly
            categories = template['categories']
            if len(categories) < 2:
                await query.answer("❌ Invalid template - needs at least 2 categories.", show_alert=True)
                return
                
            config = {
                "name": template['name'],
                "emoji": "+".join([cat.split()[0] for cat in template['categories']]),
                "discount_amount": template['discount_amount'],
                "first_category": categories[0],
                "second_category": categories[1],
                "template_id": template['id'],
                "max_products": template.get('max_products', 2),
                "min_products": template.get('min_products', 2)
            }
            
            # Initialize combo session
            interactive_combo_sessions[user_id] = {
                "template_id": template_id,
                "config": config,
                "step": "select_first_product",
                "first_product": None,
                "first_quantity": None,
                "second_product": None, 
                "second_quantity": None
            }
            
            # Show first product selection
            products_data = get_cached_products()
            first_category = config["first_category"]
            
            if first_category in products_data:
                items = products_data[first_category]
                product_buttons = []
                
                for i, item in enumerate(items):
                    product_buttons.append([InlineKeyboardButton(
                        item['name'], 
                        callback_data=f"combo_first_product_{i}"
                    )])
                
                product_buttons.append([InlineKeyboardButton("🔙 Back to Combos", callback_data="category_🎉 Combo Deals")])
                
                await query.edit_message_text(
                    f"🎮 **{config['name']}**\n\n"
                    f"💰 **Save ${config['discount_amount']}** on this combo!\n\n"
                    f"🎯 **Step 1/2:** Choose from **{first_category}**\n\n"
                    f"Select your first item:",
                    reply_markup=InlineKeyboardMarkup(product_buttons),
                    parse_mode="Markdown"
                )
            else:
                await query.answer("❌ No products available in this category.", show_alert=True)
            return
            
        except (ValueError, IndexError):
            await query.answer("❌ Invalid combo selection. Please try again.", show_alert=True)
            return

    # =================== Template-Based Combo Product Selection ===================
    elif data.startswith("combo_first_product_"):
        # Handle first product selection in template-based combos
        if user_id not in interactive_combo_sessions:
            await query.answer("❌ Combo session expired. Please start over.", show_alert=True)
            return
            
        session = interactive_combo_sessions[user_id]
        product_index = int(data.replace("combo_first_product_", ""))
        config = session["config"]
        
        # Get first category products
        products_data = get_cached_products()
        first_category = config["first_category"]
        
        if first_category not in products_data or product_index >= len(products_data[first_category]):
            await query.answer("❌ Product not found. Please try again.", show_alert=True)
            return
            
        selected_product = products_data[first_category][product_index]
        
        # Server-side validation: Reject disabled products in template combos
        if not ensure_product_available(selected_product, "template combo selection"):
            await query.answer("❌ This product is currently out of stock and cannot be selected for combos!", show_alert=True)
            return
        
        session["first_product"] = selected_product
        session["step"] = "select_first_quantity"
        
        # Show quantity selection for first product
        product_type = get_product_type(first_category)
        quantity_buttons = generate_quantity_buttons(
            product_type, 
            selected_product['name'], 
            first_category, 
            product_index, 
            selected_product.get('prices', []), 
            selected_product.get('grade'),
            selected_product.get('disabled_quantities', [])
        )
        
        # Convert to combo-specific callbacks
        combo_quantity_buttons = []
        for button_row in quantity_buttons:
            new_row = []
            for button in button_row:
                if button.callback_data.startswith("qty_"):
                    new_callback = button.callback_data.replace("qty_", "combo_first_qty_")
                    new_row.append(InlineKeyboardButton(button.text, callback_data=new_callback))
                else:
                    new_row.append(button)
            combo_quantity_buttons.append(new_row)
        
        combo_quantity_buttons.append([InlineKeyboardButton("🔙 Back to Products", callback_data="category_🎉 Combo Deals")])
        
        await query.edit_message_text(
            f"🎮 **{config['name']}**\n\n"
            f"✅ **Selected:** {selected_product['name']}\n"
            f"📦 **From:** {first_category}\n\n"
            f"💰 **Step 1/2:** Choose quantity for your first item\n\n"
            f"Select quantity:",
            reply_markup=InlineKeyboardMarkup(combo_quantity_buttons),
            parse_mode="Markdown"
        )
        
    elif data.startswith("combo_first_qty_"):
        # Handle first product quantity selection
        if user_id not in interactive_combo_sessions:
            await query.answer("❌ Combo session expired. Please start over.", show_alert=True)
            return
            
        session = interactive_combo_sessions[user_id]
        config = session["config"]
        
        # Parse quantity data
        qty_data = data.replace("combo_first_qty_", "")
        session["first_quantity"] = qty_data
        session["step"] = "select_second_product"
        
        # Show second category products
        products_data = get_cached_products()
        second_category = config["second_category"]
        
        if second_category in products_data:
            items = products_data[second_category]
            product_buttons = []
            
            for i, item in enumerate(items):
                product_buttons.append([InlineKeyboardButton(
                    item['name'], 
                    callback_data=f"combo_second_product_{i}"
                )])
            
            product_buttons.append([InlineKeyboardButton("🔙 Back to First Product", callback_data=f"combo_template_{config['template_id']}")])
            
            await query.edit_message_text(
                f"🎮 **{config['name']}**\n\n"
                f"✅ **First Item:** {session['first_product']['name']}\n"
                f"💰 **Save ${config['discount_amount']}** on this combo!\n\n"
                f"🎯 **Step 2/2:** Choose from **{second_category}**\n\n"
                f"Select your second item:",
                reply_markup=InlineKeyboardMarkup(product_buttons),
                parse_mode="Markdown"
            )
        else:
            await query.answer("❌ No products available in second category.", show_alert=True)
            
    elif data.startswith("combo_second_product_"):
        # Handle second product selection
        if user_id not in interactive_combo_sessions:
            await query.answer("❌ Combo session expired. Please start over.", show_alert=True)
            return
            
        session = interactive_combo_sessions[user_id]
        product_index = int(data.replace("combo_second_product_", ""))
        config = session["config"]
        
        # Get second category products
        products_data = get_cached_products()
        second_category = config["second_category"]
        
        if second_category not in products_data or product_index >= len(products_data[second_category]):
            await query.answer("❌ Product not found. Please try again.", show_alert=True)
            return
            
        selected_product = products_data[second_category][product_index]
        
        # Server-side validation: Reject disabled products in template combos
        if not ensure_product_available(selected_product, "template combo selection"):
            await query.answer("❌ This product is currently out of stock and cannot be selected for combos!", show_alert=True)
            return
        
        session["second_product"] = selected_product
        session["step"] = "select_second_quantity"
        
        # Show quantity selection for second product
        product_type = get_product_type(second_category)
        quantity_buttons = generate_quantity_buttons(
            product_type, 
            selected_product['name'], 
            second_category, 
            product_index, 
            selected_product.get('prices', []), 
            selected_product.get('grade'),
            selected_product.get('disabled_quantities', [])
        )
        
        # Convert to combo-specific callbacks
        combo_quantity_buttons = []
        for button_row in quantity_buttons:
            new_row = []
            for button in button_row:
                if button.callback_data.startswith("qty_"):
                    new_callback = button.callback_data.replace("qty_", "combo_second_qty_")
                    new_row.append(InlineKeyboardButton(button.text, callback_data=new_callback))
                else:
                    new_row.append(button)
            combo_quantity_buttons.append(new_row)
        
        combo_quantity_buttons.append([InlineKeyboardButton("🔙 Back to Second Category", callback_data=f"combo_template_{config['template_id']}")])
        
        await query.edit_message_text(
            f"🎮 **{config['name']}**\n\n"
            f"✅ **First Item:** {session['first_product']['name']}\n"
            f"✅ **Second Item:** {selected_product['name']}\n\n"
            f"💰 **Step 2/2:** Choose quantity for your second item\n\n"
            f"Select quantity:",
            reply_markup=InlineKeyboardMarkup(combo_quantity_buttons),
            parse_mode="Markdown"
        )
        
    elif data.startswith("combo_second_qty_"):
        # Handle second product quantity and finalize combo
        if user_id not in interactive_combo_sessions:
            await query.answer("❌ Combo session expired. Please start over.", show_alert=True)
            return
            
        session = interactive_combo_sessions[user_id]
        config = session["config"]
        
        # Parse quantity data
        qty_data = data.replace("combo_second_qty_", "")
        session["second_quantity"] = qty_data
        
        # Calculate pricing and add to cart
        first_product = session["first_product"]
        second_product = session["second_product"]
        first_qty = session["first_quantity"]
        second_qty = session["second_quantity"]
        
        # Parse prices for each product
        first_price = get_canonical_price_from_qty_data(first_product, first_qty, config["first_category"])
        second_price = get_canonical_price_from_qty_data(second_product, second_qty, config["second_category"])
        
        total_regular = first_price + second_price
        combo_price = max(1, int(total_regular - config["discount_amount"]))
        savings = total_regular - combo_price
        
        # Initialize user cart if needed
        if user_id not in user_cart:
            user_cart[user_id] = []
        
        # Add combo to cart
        combo_name = f"{config['name']}"
        user_cart[user_id].append({
            "name": combo_name,
            "price": combo_price,
            "category": "🎉 Combo Deal",
            "quantity": f"{first_product['name']} ({parse_qty_display(first_qty)}) + {second_product['name']} ({parse_qty_display(second_qty)})",
            "is_combo": True,
            "combo_items": [
                {"name": first_product['name'], "quantity": parse_qty_display(first_qty), "price": first_price},
                {"name": second_product['name'], "quantity": parse_qty_display(second_qty), "price": second_price}
            ],
            "original_price": total_regular,
            "savings": savings
        })
        
        # Clear session
        del interactive_combo_sessions[user_id]
        
        await query.edit_message_text(
            f"✅ **Combo Added to Cart!**\n\n"
            f"🎮 **{combo_name}**\n"
            f"💰 **Price:** ${combo_price} (was ${total_regular})\n"
            f"💰 **You Saved:** ${savings}!\n\n"
            f"📦 **Items:**\n"
            f"├ {first_product['name']} ({parse_qty_display(first_qty)})\n"
            f"└ {second_product['name']} ({parse_qty_display(second_qty)})\n\n"
            f"🛒 **Cart total:** {len(user_cart[user_id])} items",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🛒 View Cart", callback_data="view_cart")],
                [InlineKeyboardButton("🎉 More Combos", callback_data="category_🎉 Combo Deals")],
                [InlineKeyboardButton("🔙 Main Menu", callback_data="back_to_menu")]
            ]),
            parse_mode="Markdown"
        )
        
        await query.answer(f"✅ {combo_name} added to cart!", show_alert=False)

    # =================== Template-Based Combo Handlers ===================
    elif data.startswith("combo_template_"):
        # Enhanced input validation for template_id
        template_id = data.replace("combo_template_", "")
        if not template_id:
            await query.answer("❌ Invalid template selection. Please try again.", show_alert=True)
            return
        
        # Find template by ID (more stable than using index)
        template = None
        for t in combo_templates:
            if t.get('id') == template_id and t.get('enabled', True):
                template = t
                break
        
        # Strict validation - ensure template exists and is enabled
        if not template:
            await query.answer("❌ Template not found or disabled. Please try again.", show_alert=True)
            return
        
        # Additional validation - ensure template is still enabled
        if not template.get('enabled', True):
            await query.answer("❌ This template is currently disabled. Please select another.", show_alert=True)
            return
        
        # Create dynamic configuration from template
        categories = template['categories']
        if len(categories) < 2:
            await query.answer("❌ Invalid template - needs at least 2 categories.", show_alert=True)
            return
            
        config = {
            "name": template['name'],
            "emoji": "+".join([cat.split()[0] for cat in template['categories']]),  # Get emojis from categories
            "discount_amount": template['discount_amount'],
            "first_category": categories[0],
            "second_category": categories[1],
            "template_id": template['id'],
            "max_products": template.get('max_products', 2),
            "min_products": template.get('min_products', 2)
        }
        
        # Initialize combo session
        interactive_combo_sessions[user_id] = {
            "template_id": template_id,
            "config": config,
            "step": "select_first_product",
            "first_product": None,
            "first_quantity": None,
            "second_product": None, 
            "second_quantity": None
        }
        
        # Show first product selection
        products_data = get_cached_products()
        first_category = config["first_category"]
        
        if first_category in products_data:
            items = products_data[first_category]
            product_buttons = []
            
            for i, item in enumerate(items):
                product_buttons.append([InlineKeyboardButton(
                    f"{item['original_name']}", 
                    callback_data=f"combo_select_first_{first_category}_{i}"
                )])
            
            product_buttons.append([InlineKeyboardButton("🔙 Back to Combo Types", callback_data="category_🎮 Create Combo")])
            
            # Handle media messages properly  
            try:
                await query.edit_message_text(
                    f"{config['emoji']} **{config['name']}**\n\n"
                    f"**Step 1:** Select your {first_category} product\n\n"
                    f"💡 You'll save ${config['discount_amount']} on this combo!",
                    reply_markup=InlineKeyboardMarkup(product_buttons),
                    parse_mode="Markdown"
                )
            except Exception as e:
                if "no text in the message to edit" in str(e).lower():
                    print("🔄 Media message detected in combo template - deleting and sending new message")
                    await query.message.delete()
                    await context.bot.send_message(
                        chat_id=query.message.chat_id,
                        text=f"{config['emoji']} **{config['name']}**\n\n"
                             f"**Step 1:** Select your {first_category} product\n\n"
                             f"💡 You'll save ${config['discount_amount']} on this combo!",
                        reply_markup=InlineKeyboardMarkup(product_buttons),
                        parse_mode="Markdown"
                    )
                else:
                    raise e
        else:
            # Handle media messages properly for error case
            try:
                await query.edit_message_text(
                    f"❌ Sorry, no {first_category} products available for this combo.",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="category_🎮 Create Combo")]])
                )
            except Exception as e:
                if "no text in the message to edit" in str(e).lower():
                    print("🔄 Media message detected in combo template error - deleting and sending new message")
                    await query.message.delete()
                    await context.bot.send_message(
                        chat_id=query.message.chat_id,
                        text=f"❌ Sorry, no {first_category} products available for this combo.",
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="category_🎮 Create Combo")]]),
                        parse_mode="Markdown"
                    )
                else:
                    raise e


    # =================== Interactive Combo Product Selection ===================
    elif data.startswith("combo_select_first_"):
        # Handle first product selection in combo creation with enhanced validation
        if user_id not in interactive_combo_sessions:
            await query.answer("❌ Combo session expired. Please start over.", show_alert=True)
            # Redirect to combo templates menu
            combo_text, combo_markup = show_interactive_combo_menu(user_id)
            await query.edit_message_text(
                combo_text,
                reply_markup=combo_markup,
                parse_mode="Markdown"
            )
            return
        
        # Validate session integrity  
        session = interactive_combo_sessions[user_id]
        if not session.get('config') or not session.get('template_id'):
            await query.answer("❌ Invalid session state. Please start over.", show_alert=True)
            del interactive_combo_sessions[user_id]  # Clean up corrupted session
            return
            
        # Parse callback data: combo_select_first_{category}_{index}
        payload = data.replace("combo_select_first_", "")
        parts = payload.rsplit("_", 1)
        if len(parts) != 2:
            await query.answer("❌ Invalid selection", show_alert=True)
            return
            
        category = parts[0]
        try:
            index = int(parts[1])
        except ValueError:
            await query.answer("❌ Invalid product index", show_alert=True)
            return
        
        session = interactive_combo_sessions[user_id]
        products_data = get_cached_products()
        
        if category in products_data and index < len(products_data[category]):
            product = products_data[category][index]
            
            # Server-side validation: Reject disabled products in combos
            if not ensure_product_available(product, "combo selection"):
                await query.answer("❌ This product is currently out of stock and cannot be selected for combos!", show_alert=True)
                return
            
            # Store selected first product
            session["first_product"] = {
                "category": category,
                "index": index,
                "name": product["name"],
                "original_name": product["original_name"],
                "product_data": product
            }
            session["step"] = "select_first_quantity"
            
            # Get product type for quantity options
            if category == '🖊️ Carts':
                product_type = 'carts'
            elif category == '🌿 Flower':
                product_type = 'flower'
            elif category == '🍄 Shrooms':
                product_type = 'shrooms'
            elif category == '🧪 Syrup':
                product_type = 'syrup'
            elif category == '💊 Pills':
                product_type = 'pills'
            else:
                product_type = 'flower'  # Default
            
            # Generate quantity buttons for first product
            quantity_buttons = generate_quantity_buttons(
                product_type, 
                product["name"], 
                category, 
                index, 
                product.get('prices', []), 
                product.get('grade'),
                product.get('disabled_quantities', [])
            )
            
            # Replace quantity callback data with combo-specific callbacks
            combo_quantity_buttons = []
            for button_row in quantity_buttons:
                new_row = []
                for button in button_row:
                    if button.callback_data.startswith("qty_"):
                        # Convert regular quantity callback to combo quantity callback
                        new_callback = button.callback_data.replace("qty_", "combo_qty_first_")
                        new_row.append(InlineKeyboardButton(button.text, callback_data=new_callback))
                    else:
                        new_row.append(button)
                combo_quantity_buttons.append(new_row)
            
            # Add back button
            combo_quantity_buttons.append([InlineKeyboardButton("🔙 Back to Products", callback_data=f"combo_template_{session['template_id']}")])
            
            config = session["config"]
            await query.edit_message_text(
                f"{config['emoji']} **{config['name']}**\n\n"
                f"**Step 1:** Select quantity for **{product['original_name']}**\n\n"
                f"📦 Choose how much you want:",
                reply_markup=InlineKeyboardMarkup(combo_quantity_buttons),
                parse_mode="Markdown"
            )
        else:
            await query.answer("❌ Product not found", show_alert=True)

    elif data.startswith("combo_qty_first_"):
        # Handle first product quantity selection in combo creation
        if user_id not in interactive_combo_sessions:
            await query.answer("❌ Combo session expired. Please start over.", show_alert=True)
            return
            
        session = interactive_combo_sessions[user_id]
        
        # Parse quantity data (remove combo_qty_first_ prefix)
        qty_data = data.replace("combo_qty_first_", "")
        
        # Parse the quantity format: qty_amount_productname_category_index
        parts = qty_data.split("_")
        if len(parts) >= 2:
            quantity_type = parts[0]  # e.g., "half", "oz", "1pc", "2pc"
            
            # Store first product quantity
            session["first_quantity"] = {
                "type": quantity_type,
                "display": quantity_type
            }
            session["step"] = "select_second_product"
            
            # Now show second category products
            config = session["config"]
            second_category = config["second_category"]
            products_data = get_cached_products()
            
            if second_category in products_data:
                items = products_data[second_category]
                product_buttons = []
                
                # Create shorter callback data using category index mapping
                category_short_map = {
                    '🌿 Flower': 'f',
                    '🧪 Syrup': 's', 
                    '💊 Pills': 'p',
                    '🖊️ Carts': 'c',
                    '🍄 Shrooms': 'm'
                }
                short_category = category_short_map.get(second_category, 'o')
                
                for i, item in enumerate(items):
                    product_buttons.append([InlineKeyboardButton(
                        f"{item['original_name']}", 
                        callback_data=f"cs2_{short_category}_{i}"
                    )])
                
                product_buttons.append([InlineKeyboardButton("🔙 Back to Quantity", callback_data=f"combo_select_first_{session['first_product']['category']}_{session['first_product']['index']}")])
                
                # Show summary so far
                first_product = session["first_product"]
                first_qty = session["first_quantity"]
                
                await query.edit_message_text(
                    f"{config['emoji']} **{config['name']}**\n\n"
                    f"✅ **Step 1 Complete:**\n"
                    f"└ {first_product['original_name']} ({first_qty['display']})\n\n"
                    f"**Step 2:** Select your {second_category} product\n\n"
                    f"💡 You'll save ${config['discount_amount']} on this combo!",
                    reply_markup=InlineKeyboardMarkup(product_buttons),
                    parse_mode="Markdown"
                )
            else:
                await query.edit_message_text(
                    f"❌ Sorry, no {second_category} products available for this combo.",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="category_🎮 Create Combo")]])
                )
        else:
            await query.answer("❌ Invalid quantity selection", show_alert=True)

    elif data.startswith("combo_select_second_") or data.startswith("cs2_"):
        # Handle second product selection in combo creation
        if user_id not in interactive_combo_sessions:
            await query.answer("❌ Combo session expired. Please start over.", show_alert=True)
            return
            
        # Parse callback data: combo_select_second_{category}_{index} or cs2_{short_cat}_{index}
        if data.startswith("cs2_"):
            # New short format: cs2_{short_category}_{index}
            parts = data.replace("cs2_", "").rsplit("_", 1)
            if len(parts) != 2:
                await query.answer("❌ Invalid selection", show_alert=True)
                return
                
            short_category = parts[0]
            # Convert short category back to full category
            short_to_full_map = {
                'f': '🌿 Flower',
                's': '🧪 Syrup', 
                'p': '💊 Pills',
                'c': '🖊️ Carts',
                'm': '🍄 Shrooms'
            }
            category = short_to_full_map.get(short_category, '🌿 Flower')
        else:
            # Format: combo_select_second_{category}_{index}
            parts = data.replace("combo_select_second_", "").rsplit("_", 1)
            if len(parts) != 2:
                await query.answer("❌ Invalid selection", show_alert=True)
                return
            category = parts[0]
            
        try:
            index = int(parts[1])
        except ValueError:
            await query.answer("❌ Invalid product index", show_alert=True)
            return
        
        session = interactive_combo_sessions[user_id]
        products_data = get_cached_products()
        
        if category in products_data and index < len(products_data[category]):
            product = products_data[category][index]
            
            # Server-side validation: Reject disabled products in combos
            if not ensure_product_available(product, "combo selection"):
                await query.answer("❌ This product is currently out of stock and cannot be selected for combos!", show_alert=True)
                return
            
            # Store selected second product
            session["second_product"] = {
                "category": category,
                "index": index,
                "name": product["name"],
                "original_name": product["original_name"],
                "product_data": product
            }
            session["step"] = "select_second_quantity"
            
            # Get product type for quantity options
            if category == '🖊️ Carts':
                product_type = 'carts'
            elif category == '🌿 Flower':
                product_type = 'flower'
            elif category == '🍄 Shrooms':
                product_type = 'shrooms'
            elif category == '🧪 Syrup':
                product_type = 'syrup'
            elif category == '💊 Pills':
                product_type = 'pills'
            else:
                product_type = 'flower'  # Default
            
            # Generate quantity buttons for second product
            quantity_buttons = generate_quantity_buttons(
                product_type, 
                product["name"], 
                category, 
                index, 
                product.get('prices', []), 
                product.get('grade'),
                product.get('disabled_quantities', [])
            )
            
            # Replace quantity callback data with combo-specific callbacks
            combo_quantity_buttons = []
            for button_row in quantity_buttons:
                new_row = []
                for button in button_row:
                    if button.callback_data.startswith("qty_"):
                        # Convert regular quantity callback to combo quantity callback
                        new_callback = button.callback_data.replace("qty_", "combo_qty_second_")
                        new_row.append(InlineKeyboardButton(button.text, callback_data=new_callback))
                    else:
                        new_row.append(button)
                combo_quantity_buttons.append(new_row)
            
            # Add back button
            combo_quantity_buttons.append([InlineKeyboardButton("🔙 Back to Products", callback_data=f"combo_template_{session['template_id']}")])
            
            config = session["config"]
            first_product = session["first_product"]
            first_qty = session["first_quantity"]
            
            await query.edit_message_text(
                f"{config['emoji']} **{config['name']}**\n\n"
                f"✅ **Step 1 Complete:**\n"
                f"└ {first_product['original_name']} ({first_qty['display']})\n\n"
                f"**Step 2:** Select quantity for **{product['original_name']}**\n\n"
                f"📦 Choose how much you want:",
                reply_markup=InlineKeyboardMarkup(combo_quantity_buttons),
                parse_mode="Markdown"
            )
        else:
            await query.answer("❌ Product not found", show_alert=True)

    elif data.startswith("combo_qty_second_"):
        # Handle second product quantity selection - finalize combo creation
        if user_id not in interactive_combo_sessions:
            await query.answer("❌ Combo session expired. Please start over.", show_alert=True)
            return
            
        session = interactive_combo_sessions[user_id]
        
        # Parse quantity data (remove combo_qty_second_ prefix)
        qty_data = data.replace("combo_qty_second_", "")
        
        # Parse the quantity format: qty_amount_productname_category_index
        parts = qty_data.split("_")
        if len(parts) >= 2:
            quantity_type = parts[0]  # e.g., "half", "oz", "1pc", "2pc"
            
            # Store second product quantity
            session["second_quantity"] = {
                "type": quantity_type,
                "display": quantity_type
            }
            session["step"] = "combo_complete"
            
            # Now show the combo summary with savings calculation and add to cart option
            config = session["config"]
            first_product = session["first_product"]
            first_qty = session["first_quantity"]
            second_product = session["second_product"]
            second_qty = session["second_quantity"]
            
            # Calculate real regular prices for the selected products and quantities
            def get_product_price(product_data, quantity_type, category):
                """Extract real price for specific product and quantity"""
                if not product_data.get('prices'):
                    # Fallback pricing based on category
                    if category == '🖊️ Carts':
                        if '1pc' in quantity_type: return 40
                        elif '2pc' in quantity_type: return 45
                        elif '3pc' in quantity_type: return 50
                        elif '10pc' in quantity_type: return 120
                        else: return 40
                    elif category == '🌿 Flower':
                        if 'oz' in quantity_type: return 160
                        elif 'half' in quantity_type: return 80
                        elif '7th' in quantity_type: return 50
                        elif '8th' in quantity_type: return 35
                        else: return 80
                    elif category == '🍄 Shrooms':
                        if 'oz' in quantity_type: return 180
                        elif 'half' in quantity_type: return 90
                        elif '8th' in quantity_type: return 40
                        else: return 40
                    return 50  # Default fallback
                
                # Try to parse from price lines
                for price_line in product_data['prices']:
                    if quantity_type in price_line or quantity_type.replace('pc', ' for') in price_line:
                        price_match = re.search(r'\$([0-9,]+)', price_line)
                        if price_match:
                            return float(price_match.group(1).replace(',', ''))
                
                # If not found, use category defaults
                return get_canonical_price({'prices': []}, quantity_type, category)
            
            # Get real prices for both products
            regular_price_1 = get_canonical_price(
                first_product['product_data'], 
                first_qty['type'], 
                first_product['category']
            )
            regular_price_2 = get_canonical_price(
                second_product['product_data'], 
                second_qty['type'], 
                second_product['category']
            )
            
            total_regular = regular_price_1 + regular_price_2
            combo_price = max(1, int(total_regular - config["discount_amount"]))
            savings = total_regular - combo_price
            
            combo_summary = f"{config['emoji']} **{config['name']} Summary**\n\n"
            combo_summary += f"📦 **Your Combo:**\n"
            combo_summary += f"├ {first_product['original_name']} ({first_qty['display']})\n"
            combo_summary += f"└ {second_product['original_name']} ({second_qty['display']})\n\n"
            combo_summary += f"💰 **Pricing:**\n"
            combo_summary += f"├ Regular Total: ~~${total_regular}~~\n"
            combo_summary += f"├ Combo Price: **${combo_price}**\n"
            combo_summary += f"└ **You Save: ${savings}! (${config['discount_amount']} off)**\n\n"
            combo_summary += f"Ready to add this combo to your cart?"
            
            buttons = [
                [InlineKeyboardButton(f"🛒 Add Combo to Cart - ${combo_price}", callback_data="finalize_combo")],
                [InlineKeyboardButton("🔙 Back to Quantity", callback_data=f"combo_select_second_{second_product['category']}_{second_product['index']}")],
                [InlineKeyboardButton("❌ Cancel Combo", callback_data="category_🎮 Create Combo")]
            ]
            
            await query.edit_message_text(
                combo_summary,
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="Markdown"
            )
        else:
            await query.answer("❌ Invalid quantity selection", show_alert=True)

    elif data == "finalize_combo":
        # Handle finalizing and adding combo to cart
        if user_id not in interactive_combo_sessions:
            await query.answer("❌ Combo session expired. Please start over.", show_alert=True)
            return
            
        session = interactive_combo_sessions[user_id]
        
        if session["step"] != "combo_complete":
            await query.answer("❌ Combo not ready for checkout", show_alert=True)
            return
        
        # Get all combo details
        config = session["config"]
        first_product = session["first_product"]
        first_qty = session["first_quantity"]
        second_product = session["second_product"]
        second_qty = session["second_quantity"]
        
        # Critical re-validation: Check if any combo components are now disabled
        if not ensure_product_available(first_product.get('product_data', first_product), "combo finalization"):
            await query.answer("❌ First product is now out of stock! Please restart combo selection.", show_alert=True)
            del interactive_combo_sessions[user_id]
            return
        
        if not ensure_product_available(second_product.get('product_data', second_product), "combo finalization"):
            await query.answer("❌ Second product is now out of stock! Please restart combo selection.", show_alert=True)
            del interactive_combo_sessions[user_id]
            return
        
        # Calculate real prices for both products
        def get_product_price(product_data, quantity_type, category):
            """Extract real price for specific product and quantity"""
            if not product_data.get('prices'):
                # Fallback pricing based on category
                if category == '🖊️ Carts':
                    if '1pc' in quantity_type: return 40
                    elif '2pc' in quantity_type: return 45
                    elif '3pc' in quantity_type: return 50
                    elif '10pc' in quantity_type: return 120
                    else: return 40
                elif category == '🌿 Flower':
                    if 'oz' in quantity_type: return 160
                    elif 'half' in quantity_type: return 80
                    elif '7th' in quantity_type: return 50
                    elif '8th' in quantity_type: return 35
                    else: return 80
                elif category == '🍄 Shrooms':
                    if 'oz' in quantity_type: return 180
                    elif 'half' in quantity_type: return 90
                    elif '8th' in quantity_type: return 40
                    else: return 40
                return 50  # Default fallback
            
            # Try to parse from price lines
            for price_line in product_data['prices']:
                if quantity_type in price_line or quantity_type.replace('pc', ' for') in price_line:
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    if price_match:
                        return float(price_match.group(1).replace(',', ''))
            
            # If not found, use category defaults
            return get_canonical_price({'prices': []}, quantity_type, category)
        
        # Get real prices for both products
        regular_price_1 = get_canonical_price(
            first_product['product_data'], 
            first_qty['type'], 
            first_product['category']
        )
        regular_price_2 = get_canonical_price(
            second_product['product_data'], 
            second_qty['type'], 
            second_product['category']
        )
        
        # Calculate combo pricing
        total_regular = regular_price_1 + regular_price_2
        combo_price = max(1, int(total_regular - config["discount_amount"]))
        savings = total_regular - combo_price
        
        # Create combo items for detailed display
        combo_items = [
            {
                "name": first_product['original_name'],
                "category": first_product['category'], 
                "quantity": first_qty['display'],
                "price": regular_price_1
            },
            {
                "name": second_product['original_name'],
                "category": second_product['category'],
                "quantity": second_qty['display'],
                "price": regular_price_2
            }
        ]
        
        # Add combo to cart using correct list format
        if user_id not in user_cart:
            user_cart[user_id] = []
        
        combo_name = f"🎮 {config['name']}"
        user_cart[user_id].append({
            "name": combo_name,
            "price": combo_price,
            "original_price": total_regular,
            "savings": savings,
            "items": combo_items,
            "is_combo": True,
            "combo_type": "template",
            "quantity": f"{first_product['original_name']} ({first_qty['display']}) + {second_product['original_name']} ({second_qty['display']})"
        })
        save_bot_data()  # Save after cart changes
        
        # Clean up combo session
        del interactive_combo_sessions[user_id]
        
        # Show success message with options
        success_buttons = [
            [InlineKeyboardButton("🛒 View Cart", callback_data="view_cart")],
            [InlineKeyboardButton("🎮 Create Another Combo", callback_data="category_🎮 Create Combo")],
            [InlineKeyboardButton("🛍️ Browse Products", callback_data="browse_products")]
        ]
        
        await query.edit_message_text(
            f"✅ **Combo Added to Cart!**\n\n"
            f"🎮 **{config['name']}**\n"
            f"💰 **Price:** ${combo_price} (was ${total_regular})\n"
            f"💰 **You Saved:** ${savings}!\n\n"
            f"📦 **Items:**\n"
            f"├ {first_product['original_name']} ({first_qty['display']})\n"
            f"└ {second_product['original_name']} ({second_qty['display']})\n\n"
            f"🛒 **Cart total:** {len(user_cart[user_id])} items\n\n"
            f"What would you like to do next?",
            reply_markup=InlineKeyboardMarkup(success_buttons),
            parse_mode="Markdown"
        )
        
        await query.answer(f"✅ {config['name']} added to cart!", show_alert=False)

    elif data.startswith("add_"):
        # Check if shop is open before allowing add to cart
        if not is_shop_open:
            await query.answer("🔴 Shop is currently closed - ordering disabled!", show_alert=True)
            return
        
        # Parse "add_SafeProductName_Category_index"
        try:
            parts = data.split("_")
            if len(parts) >= 4:
                # Extract category and index from the end
                index = int(parts[-1])
                category = parts[-2]
                safe_name = "_".join(parts[1:-2])  # Everything between 'add' and last two parts
            else:
                # Fallback for simpler format
                safe_name = parts[1]
                category = "Products"
                index = 0
        except (ValueError, IndexError) as e:
            print(f"❌ Error parsing add callback: {data}, error: {e}")
            await query.answer("❌ Error adding item to cart")
            return
        
        products_data = get_cached_products()
        if category in products_data:
            items = products_data[category]
            if index < len(items):
                item = items[index]
                
                # Server-side validation: Reject disabled products
                if not ensure_product_available(item, "cart addition"):
                    await query.answer("❌ This product is currently out of stock and cannot be added to cart!", show_alert=True)
                    return
                
                # Initialize cart as list format (consistent with combos)
                if user_id not in user_cart:
                    user_cart[user_id] = []
                cart = user_cart[user_id]
                
                # Use original name with quantity for cart (for consistent pricing)
                item_name = item['original_name']
                
                # Get price for the item that was just added
                item_price = 0
                quantity_display = "1"
                
                # Extract quantity from callback data to find the right price
                if 'qty_' in data:
                    qty_part = data.split('qty_')[1].split('_')[0]  # Get just the quantity part
                    quantity_display = qty_part
                    
                    # Look through the item's prices to find the matching quantity
                    if item.get('prices'):
                        for price_line in item['prices']:
                            price_match = re.search(r'\$([0-9,]+)', price_line)
                            if price_match:
                                price_value = float(price_match.group(1).replace(',', ''))
                                
                                # Match quantity types to price lines
                                if (qty_part == '8th' and '🎱' in price_line) or \
                                   (qty_part == '7th' and '🪙' in price_line) or \
                                   (qty_part == 'half' and '🥝' in price_line) or \
                                   (qty_part == 'oz' and '🧅' in price_line and '🧅🧅' not in price_line) or \
                                   (qty_part == '2oz' and '🧅🧅' in price_line) or \
                                   (qty_part == 'qp' and '🍔' in price_line) or \
                                   (qty_part in price_line):  # For carts: 1pc, 2pc, etc.
                                    item_price = price_value
                                    break
                
                # If no specific quantity, try to get default price
                if item_price == 0 and item.get('prices'):
                    price_match = re.search(r'\$([0-9,]+)', item['prices'][0])
                    if price_match:
                        item_price = float(price_match.group(1).replace(',', ''))
                
                # Add item to cart as dictionary with pricing information
                cart_item = {
                    "name": f"{item_name} ({quantity_display})" if 'qty_' in data else item_name,
                    "price": item_price,
                    "quantity": quantity_display,
                    "is_combo": False,
                    "category": item.get('category', 'Unknown')
                }
                
                cart.append(cart_item)
                user_cart[user_id] = cart
                save_bot_data()  # Save after cart changes
                
                # Calculate cart total by going through all items in cart (list format)
                cart_total = 0
                for cart_item in cart:
                    if isinstance(cart_item, dict):
                        cart_total += cart_item.get('price', 0)
                
                # Show success message
                await query.answer(f"✅ Added {item_name} to cart!", show_alert=False)
                
                # Create navigation buttons
                buttons = [
                    [InlineKeyboardButton("🛒 View Cart", callback_data="view_cart")],
                    [InlineKeyboardButton("🛍️ Continue", callback_data="browse_products")]
                ]
                
                # Format the message with clear price information
                price_display = f"${item_price:.0f}" if item_price > 0 else "Price varies"
                total_display = f"${cart_total:.0f}"
                item_display_name = cart_item['name']
                
                # Show unified cart display instead of simple message
                # Add fire sale header to cart if active
                fire_sale_header = "🔥 **FIRE SALE ACTIVE - DISCOUNTED PRICES!** 🔥\n\n" if is_sale_active else ""
                cart_text = f"✅ *Added to Cart!*\n\n🛒 *Your Cart:*\n\n{fire_sale_header}"
                cart_total = 0
                
                # Handle list-based cart structure
                for item_data in cart:
                    if isinstance(item_data, dict):
                        # New cart structure with detailed item data
                        item_name = item_data.get('name', 'Unknown Item')
                        item_price = item_data.get('price', 0)
                        item_quantity = item_data.get('quantity', '1')
                        item_category = item_data.get('category', 'Unknown')
                        is_combo = item_data.get('is_combo', False)
                        
                        # Get category-specific emoji
                        if is_combo:
                            quantity_emoji = '🎉'
                        else:
                            quantity_emoji = get_category_emoji(item_category)
                        
                        if is_combo:
                            # Special display for combo items
                            original_price = item_data.get('original_price', item_price)
                            savings = item_data.get('savings', 0)
                            cart_text += f"🎉 **{item_name}**\n"
                            cart_text += f"   {quantity_emoji} {item_quantity}\n"
                            cart_text += f"   💰 ${item_price} (was ${original_price}, saved ${savings})\n\n"
                        else:
                            # Regular item display with category-specific emoji
                            cart_text += f"• {quantity_emoji} **{item_name}**\n"
                            cart_text += f"   {item_quantity}\n"
                            cart_text += f"   💰 ${item_price}\n\n"
                        
                        cart_total += item_price
                    else:
                        # Legacy cart format fallback
                        cart_text += f"• {item_data}\n"
                
                # Calculate final total
                if cart_total > 0:
                    cart_text += f"💰 **Total: ${cart_total:.2f}**"
                
                # Use view_cart action buttons instead of simple navigation
                cart_buttons = [
                    [InlineKeyboardButton("📦 Place Order", callback_data="place_order")],
                    [InlineKeyboardButton("🛍️ Continue", callback_data="browse_products")],
                    [InlineKeyboardButton("🗑️ Clear Cart", callback_data="clear_cart")]
                ]
                
                await safe_edit_or_replace_message(
                    query,
                    cart_text,
                    reply_markup=InlineKeyboardMarkup(cart_buttons),
                    parse_mode="Markdown"
                )

    elif data == "view_cart":
        await query.answer()
        cart = user_cart.get(user_id, [])
        
        if not cart:
            buttons = [[InlineKeyboardButton("🛍️ Start Shopping", callback_data="browse_products")]]
            await safe_edit_or_replace_message(
                query,
                "🛒 Your cart is empty.\n\nStart shopping to add items!",
                reply_markup=InlineKeyboardMarkup(buttons)
            )
            return

        # Add fire sale header to cart if active
        fire_sale_header = "🔥 **FIRE SALE ACTIVE - DISCOUNTED PRICES!** 🔥\n\n" if is_sale_active else ""
        cart_text = f"🛒 *Your Cart:*\n\n{fire_sale_header}"
        
        # Handle list-based cart structure for display
        for item_data in cart:
            if isinstance(item_data, dict):
                # New cart structure with detailed item data
                item_name = item_data.get('name', 'Unknown Item')
                stored_price = item_data.get('price', 0)
                item_quantity = item_data.get('quantity', '1')
                item_category = item_data.get('category', 'Unknown')
                is_combo = item_data.get('is_combo', False)
                
                # Use unified pricing logic for consistent display
                effective_price = get_effective_item_price(item_data)
                
                # Get category-specific emoji
                if is_combo:
                    quantity_emoji = '🎉'
                else:
                    quantity_emoji = get_category_emoji(item_category)
                
                if is_combo:
                    # Special display for combo items (already have discounts applied)
                    original_price = item_data.get('original_price', stored_price)
                    savings = item_data.get('savings', 0)
                    cart_text += f"🎉 **{item_name}**\n"
                    cart_text += f"   {quantity_emoji} {item_quantity}\n"
                    cart_text += f"   💰 ${effective_price} (was ${original_price}, saved ${savings})\n\n"
                else:
                    # Regular item display with unified pricing
                    cart_text += f"• {quantity_emoji} **{item_name}**\n"
                    cart_text += f"   {item_quantity}\n"
                    
                    # Show fire sale pricing if effective price differs from stored price
                    if is_sale_active and effective_price != stored_price:
                        original_with_strike = apply_strikethrough(f"${stored_price}")
                        cart_text += f"   💰 {original_with_strike} ${effective_price} 🔥\n\n"
                    else:
                        cart_text += f"   💰 ${effective_price}\n\n"
            else:
                # Legacy cart format fallback - show warning since these don't count toward total
                cart_text += f"• ⚠️ {item_data} (legacy item - not counted in total)\n"
        
        # Use enhanced cart total calculation with spin discounts
        cart_breakdown = calculate_cart_total_with_discounts(user_id)
        subtotal = cart_breakdown["subtotal"]
        discount_lines = cart_breakdown["discount_lines"]
        total_discount = cart_breakdown["total_discount"]
        final_total = cart_breakdown["final_total"]
        
        # Display pricing breakdown
        if subtotal > 0:
            cart_text += "─" * 25 + "\n"
            cart_text += f"💰 **Subtotal: ${subtotal:.2f}**\n"
            
            # Show spin discount lines if any
            if discount_lines:
                for discount_line in discount_lines:
                    cart_text += f"🎁 {discount_line['label']}: **-${discount_line['amount']:.2f}**\n"
                cart_text += "─" * 25 + "\n"
                cart_text += f"✨ **Final Total: ${final_total:.2f}** ✨\n"
            else:
                cart_text += f"✨ **Total: ${final_total:.2f}**\n"
            
            # Show generic minimum info (actual minimum calculated at checkout based on address)
            cart_text += f"\n📏 *Minimum order varies by delivery distance ($30-$100)*\n"
            
            if discount_lines:
                cart_text += f"💡 *You save ${total_discount:.2f} with spin rewards!*\n"
            
            cart_text += f"\n💡 *Save $2-$10 or get freebies with meetup orders!*"
        
        # Always show order buttons - minimum will be checked after address is provided
        buttons = []
        buttons.append([InlineKeyboardButton("🚚 Delivery", callback_data="checkout_delivery")])
        buttons.append([InlineKeyboardButton("🤝 Meetup", callback_data="checkout_meetup")])
        
        buttons.extend([
            [InlineKeyboardButton("🛍️ Continue", callback_data="browse_products")],
            [InlineKeyboardButton("🗑️ Clear Cart", callback_data="clear_cart")]
        ])
        
        await safe_edit_or_replace_message(
            query,
            cart_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )

    elif data == "place_order":
        # First validate minimum order requirement
        cart = user_cart.get(user_id, [])
        if not cart:
            await safe_edit_or_replace_message(
                query,
                "🛒 Your cart is empty.\n\nStart shopping to add items!",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🛍️ Start Shopping", callback_data="browse_products")]])
            )
            return
        
        # Use centralized cart total calculation
        total = calculate_cart_total(user_id)
        
        # Check minimum order requirement
        if total < minimum_order_amount:
            amount_needed = minimum_order_amount - total
            await safe_edit_or_replace_message(
                query,
                f"🛒 Cart: ${total:.2f} — Heads up!\n\n"
                f"Orders under ${minimum_order_amount:.2f} might not get delivered (we'll try though!)\n\n"
                f"**Safer bets:**\n"
                f"✅ Add ${amount_needed:.2f} more = guaranteed delivery\n"
                f"✅ Switch to Meetup = save $2-$10 + lower minimum\n\n"
                f"Still wanna order as-is? You can!",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🛍️ Add More Items", callback_data="browse_products")],
                    [InlineKeyboardButton("🤝 Try Meetup", callback_data="checkout_meetup")],
                    [InlineKeyboardButton("📦 Order Anyway", callback_data="checkout_delivery_force")]
                ]),
                parse_mode="Markdown"
            )
            return
        
        # Legacy place_order - redirect to new simplified flow
        await query.answer("🔄 Updated checkout flow - please use the new delivery/meetup buttons in your cart!", show_alert=True)
        
        # Show cart with new buttons by directly calling cart display logic
        cart = user_cart.get(user_id, [])
        
        if not cart:
            buttons = [[InlineKeyboardButton("🛍️ Start Shopping", callback_data="browse_products")]]
            await safe_edit_or_replace_message(
                query,
                "🛒 Your cart is empty.\n\nStart shopping to add items!",
                reply_markup=InlineKeyboardMarkup(buttons)
            )
            return
        
        # Display cart with new checkout buttons - truncated for space, full logic preserved
        # This mirrors the view_cart logic without recursion
        fire_sale_header = "🔥 **FIRE SALE ACTIVE - DISCOUNTED PRICES!** 🔥\n\n" if is_sale_active else ""
        cart_text = f"🛒 *Your Cart:*\n\n{fire_sale_header}"
        
        total_price = calculate_cart_total(user_id)
        
        # Add cart items (simplified for space)
        for item_data in cart:
            if isinstance(item_data, dict):
                item_name = item_data.get('name', 'Unknown Item')
                item_quantity = item_data.get('quantity', '1')
                item_category = item_data.get('category', 'Unknown')
                effective_price = get_effective_item_price(item_data)
                quantity_emoji = get_category_emoji(item_category)
                cart_text += f"• {quantity_emoji} **{item_name}**\n"
                cart_text += f"   {item_quantity} → ${effective_price}\n\n"
        
        cart_text += f"💡 *Save $2-$10 or get freebies with meetup orders!*\n"
        cart_text += f"💰 **Total: ${total_price:.2f}**"
        
        # Show new checkout buttons
        if total_price >= minimum_order_amount:
            cart_buttons = [
                [InlineKeyboardButton("🚚 Delivery", callback_data="checkout_delivery")],
                [InlineKeyboardButton("🤝 Meetup", callback_data="checkout_meetup")],
                [InlineKeyboardButton("🛍️ Continue", callback_data="browse_products")],
                [InlineKeyboardButton("🗑️ Clear Cart", callback_data="clear_cart")]
            ]
        else:
            needed = minimum_order_amount - total_price
            cart_buttons = [
                [InlineKeyboardButton("🛍️ Continue", callback_data="browse_products")],
                [InlineKeyboardButton("🗑️ Clear Cart", callback_data="clear_cart")]
            ]
            cart_text += f"\n\n⚠️ **Minimum order: ${minimum_order_amount}**\nAdd ${needed:.2f} more to checkout"
        
        await safe_edit_or_replace_message(
            query,
            cart_text,
            reply_markup=InlineKeyboardMarkup(cart_buttons),
            parse_mode="Markdown"
        )
        return
    
    elif data == "order_below_minimum":
        # Handle disabled order button click - provide helpful guidance
        total = calculate_cart_total(user_id)
        delta_needed = max(0, minimum_order_amount - total)
        
        await safe_edit_or_replace_message(
            query,
            f"❌ **Cannot Place Order**\n\n"
            f"**Your Total:** ${total:.2f}\n"
            f"**Minimum Order:** ${minimum_order_amount:.2f}\n"
            f"**Add ${delta_needed:.2f} more** to reach the minimum.\n\n"
            f"Continue shopping to add more items to your cart.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🛍️ Continue", callback_data="browse_products")],
                [InlineKeyboardButton("🔙 Back to Cart", callback_data="view_cart")]
            ]),
            parse_mode="Markdown"
        )
        
    elif data == "clear_cart":
        # Clear the user's cart BUT preserve prize items
        cart = user_cart.get(user_id, [])
        
        # Keep only prize items (they should stay until used or expired after 24 hours)
        prize_items = [item for item in cart if item.get('is_prize', False)]
        regular_items_count = len(cart) - len(prize_items)
        
        user_cart[user_id] = prize_items
        save_bot_data()  # Save after clearing cart
        
        # Customize message based on what was cleared
        if regular_items_count == 0 and prize_items:
            # Cart only had prizes - nothing to clear
            clear_message = (
                f"ℹ️ **Nothing to Clear**\n\n"
                f"Your cart only contains {len(prize_items)} prize item(s).\n\n"
                f"🎁 Prize items stay in your cart until used or expired (24 hours).\n\n"
                f"Add regular items to continue shopping!"
            )
        elif prize_items and regular_items_count > 0:
            # Mixed cart - cleared regular items, kept prizes
            clear_message = (
                f"🗑️ **Cart Cleared!**\n\n"
                f"✅ Removed {regular_items_count} regular item(s)\n"
                f"🎁 Kept {len(prize_items)} prize item(s) (use within 24 hours)\n\n"
                f"Ready to start shopping?"
            )
        else:
            # No prizes - cart is fully empty
            clear_message = (
                "🗑️ **Cart Cleared!**\n\n"
                "Your cart is now empty.\n\n"
                "Ready to start shopping?"
            )
        
        await safe_edit_or_replace_message(
            query,
            clear_message,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🛍️ Browse Products", callback_data="browse_products")],
                [InlineKeyboardButton("🏠 Main Menu", callback_data="main_menu")]
            ]),
            parse_mode="Markdown"
        )
    
    # =================== NEW SIMPLIFIED CHECKOUT FLOW ===================
    
    elif data == "checkout_delivery":
        # New simplified delivery flow - ask for address FIRST, validate minimum AFTER
        await query.answer()
        
        # Set checkout state for address capture
        context.user_data['checkout_stage'] = 'awaiting_address'
        context.user_data['checkout_type'] = 'delivery' 
        context.user_data['checkout_started_at'] = datetime.now()
        
        # Check for saved addresses - load on-demand
        user_address_list = get_user_addresses(user_id, user_addresses)
        
        buttons = []
        
        # Show saved address option if available
        if user_address_list:
            buttons.append([InlineKeyboardButton("📍 Use Saved Address", callback_data="use_saved_address")])
            address_text = (
                "Enter your address below or use a saved address\n\n"
                "Include directional letters for street (N, S, E, W)\n"
                "Example: 2354 N Broad St (NOT 2354 Broad St.)\n\n"
                "⚠️ **Please wait at least 10 secs after entering**"
            )
        else:
            address_text = (
                "Enter your delivery address below\n\n"
                "Include directional letters for street (N, S, E, W)\n"
                "Example: 2354 N Broad St (NOT 2354 Broad St.)\n\n"
                "⚠️ **Please wait at least 10 secs after entering**"
            )
        
        buttons.append([InlineKeyboardButton("🔙 Back to Cart", callback_data="back_to_cart")])
        
        await safe_edit_or_replace_message(
            query,
            address_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    elif data == "checkout_delivery_force":
        # User chose to proceed with order despite being below minimum
        await query.answer()
        
        # Set conditional order flags (force to True since user chose "Order Anyway")
        total = calculate_cart_total(user_id)
        context.user_data['is_conditional'] = True
        context.user_data['amount_short'] = minimum_order_amount - total
        context.user_data['expected_minimum'] = minimum_order_amount
        
        # Proceed to address entry just like normal checkout
        context.user_data['checkout_stage'] = 'awaiting_address'
        context.user_data['checkout_type'] = 'delivery' 
        context.user_data['checkout_started_at'] = datetime.now()
        
        # Check for saved addresses - load on-demand
        user_address_list = get_user_addresses(user_id, user_addresses)
        
        buttons = []
        
        # Show saved address option if available
        if user_address_list:
            buttons.append([InlineKeyboardButton("📍 Use Saved Address", callback_data="use_saved_address")])
            address_text = (
                "Enter your address below or use a saved address\n\n"
                "Include directional letters for street (N, S, E, W)\n"
                "Example: 2354 N Broad St (NOT 2354 Broad St.)\n\n"
                "⚠️ **Please wait at least 10 secs after entering**"
            )
        else:
            address_text = (
                "Enter your delivery address below\n\n"
                "Include directional letters for street (N, S, E, W)\n"
                "Example: 2354 N Broad St (NOT 2354 Broad St.)\n\n"
                "⚠️ **Please wait at least 10 secs after entering**"
            )
        
        buttons.append([InlineKeyboardButton("🔙 Back to Cart", callback_data="back_to_cart")])
        
        await safe_edit_or_replace_message(
            query,
            address_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    elif data == "checkout_meetup":
        # New simplified meetup flow - creates order immediately
        await query.answer()
        
        # Create meetup order directly - reuse existing meetup logic
        # Check if cart is not empty
        user_cart_items = user_cart.get(user_id, [])
        if not user_cart_items:
            await safe_edit_or_replace_message(
                query,
                "❌ **Your cart is empty!**\n\nAdd items to your cart first before placing an order.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🛍️ Start Shopping", callback_data="browse_products")],
                    [InlineKeyboardButton("🔙 Back to Cart", callback_data="back_to_cart")]
                ]),
                parse_mode="Markdown"
            )
            return
        
        # Get cart breakdown with spin discounts
        cart_breakdown = calculate_cart_total_with_discounts(user_id)
        subtotal = cart_breakdown["subtotal"]
        discount_lines = cart_breakdown["discount_lines"]
        total_discount = cart_breakdown["total_discount"]
        final_total = cart_breakdown["final_total"]
        
        # CRITICAL: Store discount breakdown for order finalization to prevent "fake" discounts
        # This ensures only prizes shown at checkout are applied, not new ones won after viewing checkout
        order_address_state[user_id] = {
            'checkout_discounts': discount_lines,
            'checkout_subtotal': subtotal,
            'checkout_total_discount': total_discount,
            'checkout_final_total': final_total
        }
        
        # Build meetup text with pricing breakdown
        meetup_text = f"🤝 **Place Order for Meetup**\n\n"
        
        # Show pricing breakdown
        meetup_text += f"💰 **Subtotal:** ${subtotal:.2f}\n"
        if discount_lines:
            for discount_line in discount_lines:
                meetup_text += f"🎁 {discount_line['label']}: -${discount_line['amount']:.2f}\n"
            meetup_text += f"✨ **Final Total:** ${final_total:.2f}\n\n"
        else:
            meetup_text += f"✨ **Total:** ${final_total:.2f}\n\n"
        
        meetup_text += (
            f"✨ **How Meetup Works:**\n"
            f"• Order processed immediately\n"
            f"• Staff will contact you via DM\n"
            f"• Coordinate convenient meetup location\n"
            f"• Save money on delivery fees!\n\n"
            f"Ready to place your meetup order?"
        )
        
        buttons = [
            [InlineKeyboardButton("✅ Confirm Meetup Order", callback_data="confirm_meetup_order")],
            [InlineKeyboardButton("🔙 Back to Cart", callback_data="back_to_cart")]
        ]
        
        await safe_edit_or_replace_message(
            query,
            meetup_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    elif data == "use_saved_address":
        # Show saved addresses for delivery checkout
        await query.answer()
        
        # Load user addresses on-demand
        user_address_list = get_user_addresses(user_id, user_addresses)
        
        if not user_address_list:
            await safe_edit_or_replace_message(
                query,
                "❌ **No Saved Addresses**\n\nYou don't have any saved addresses yet.\n\nPlease type your delivery address below:",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔙 Back to Cart", callback_data="back_to_cart")]
                ]),
                parse_mode="Markdown"
            )
            return
        
        buttons = []
        for i, addr in enumerate(user_address_list):
            clean_addr = strip_coordinates_from_address(addr['address'])
            buttons.append([InlineKeyboardButton(f"📍 {addr['name']}: {clean_addr[:40]}{'...' if len(clean_addr) > 40 else ''}", callback_data=f"order_address_{i}")])
        
        buttons.append([InlineKeyboardButton("🔙 Back to Delivery", callback_data="checkout_delivery")])
        
        await safe_edit_or_replace_message(
            query,
            "📍 **Choose a Saved Address:**\n\nSelect an address for delivery:",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    elif data == "back_to_cart":
        # Clear checkout state and return to cart
        context.user_data.pop('checkout_stage', None)
        context.user_data.pop('checkout_type', None)
        context.user_data.pop('checkout_started_at', None)
        
        # Show cart again - direct logic without recursion
        cart = user_cart.get(user_id, [])
        
        if not cart:
            buttons = [[InlineKeyboardButton("🛍️ Start Shopping", callback_data="browse_products")]]
            await safe_edit_or_replace_message(
                query,
                "🛒 Your cart is empty.\n\nStart shopping to add items!",
                reply_markup=InlineKeyboardMarkup(buttons)
            )
            return
        
        # Show cart with new checkout buttons
        fire_sale_header = "🔥 **FIRE SALE ACTIVE - DISCOUNTED PRICES!** 🔥\n\n" if is_sale_active else ""
        cart_text = f"🛒 *Your Cart:*\n\n{fire_sale_header}"
        total_price = calculate_cart_total(user_id)
        
        # Add cart items
        for item_data in cart:
            if isinstance(item_data, dict):
                item_name = item_data.get('name', 'Unknown Item')
                item_quantity = item_data.get('quantity', '1')
                item_category = item_data.get('category', 'Unknown')
                effective_price = get_effective_item_price(item_data)
                quantity_emoji = get_category_emoji(item_category)
                cart_text += f"• {quantity_emoji} **{item_name}**\n"
                cart_text += f"   {item_quantity} → ${effective_price}\n\n"
        
        cart_text += f"💡 *Save $2-$10 or get freebies with meetup orders!*\n"
        cart_text += f"💰 **Total: ${total_price:.2f}**"
        
        # Show appropriate buttons based on total
        if total_price >= minimum_order_amount:
            cart_buttons = [
                [InlineKeyboardButton("🚚 Delivery", callback_data="checkout_delivery")],
                [InlineKeyboardButton("🤝 Meetup", callback_data="checkout_meetup")],
                [InlineKeyboardButton("🛍️ Continue", callback_data="browse_products")],
                [InlineKeyboardButton("🗑️ Clear Cart", callback_data="clear_cart")]
            ]
        else:
            needed = minimum_order_amount - total_price
            cart_buttons = [
                [InlineKeyboardButton("🛍️ Continue", callback_data="browse_products")],
                [InlineKeyboardButton("🗑️ Clear Cart", callback_data="clear_cart")]
            ]
            cart_text += f"\n\n⚠️ **Minimum order: ${minimum_order_amount}**\nAdd ${needed:.2f} more to checkout"
        
        await safe_edit_or_replace_message(
            query,
            cart_text,
            reply_markup=InlineKeyboardMarkup(cart_buttons),
            parse_mode="Markdown"
        )
        return

    elif data == "unlock_menu":
        count = user_purchase_count.get(user_id, 0)
        if count >= 2:
            hidden_unlocked.add(user_id)
            save_bot_data()  # Save the unlock status
            
            # Show popup alert as requested
            await query.answer("🎉 You have unlocked hidden menu items, happy shopping 🛍️", show_alert=True)
            
            await query.edit_message_text(
                "✅ *Access granted to exclusive products!*\n\nEnjoy browsing your new premium selections.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔓 Open Hidden Menu", callback_data="exclusive_menu")],
                    [InlineKeyboardButton("🏠 Back to Main Menu", callback_data="back_to_menu")]
                ]),
                parse_mode="Markdown"
            )
        else:
            await query.edit_message_text(f"❌ You need {2-count} more completed orders to unlock the exclusive menu.")

    elif data == "exclusive_menu":
        # Show hidden categories (syrup and pills) for qualified users
        user_id = query.from_user.id
        has_hidden_access = user_id in hidden_unlocked
        is_admin = user_id in ADMIN_USER_IDS
        
        # Guard against unauthorized access
        if not has_hidden_access and not is_admin:
            await query.edit_message_text(
                "🔒 *Access Denied*\n\nYou need 2+ completed orders to access the exclusive menu.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🏠 Back to Main Menu", callback_data="back_to_menu")]
                ]),
                parse_mode="Markdown"
            )
            return
        
        products_data = get_products_for_user(user_id)
        
        # Get hidden categories that user now has access to
        hidden_categories = []
        for category, products in products_data.items():
            if category in ["🧪 Syrup", "💊 Pills"]:
                hidden_categories.append(category)
        
        if hidden_categories:
            category_buttons = []
            for category in hidden_categories:
                category_buttons.append([InlineKeyboardButton(f"{category}", callback_data=f"category_{category}")])
            
            category_buttons.append([InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")])
            
            await query.edit_message_text(
                "🔒 *Exclusive Menu*\n\nSelect a premium category:\n\n🧪 **Syrup** - Premium lean options\n💊 **Pills** - Exclusive pill varieties",
                reply_markup=InlineKeyboardMarkup(category_buttons),
                parse_mode="Markdown"
            )
        else:
            await query.edit_message_text("🔒 No exclusive categories available at the moment.")

    elif data == "back_to_menu" or data == "main_menu":
        # Use the new media-enhanced menu function for consistent experience
        await show_main_menu(query, context, user_id, is_callback=True)

    elif data == "quick_order":
        await handle_quick_order(query, context, user_id)
    
    elif data == "confirm_quick_order":
        await handle_confirm_quick_order(query, context, user_id)
    
    elif data == "cancel_quick_order":
        await handle_cancel_quick_order(query, context, user_id)
    
    elif data == "mute_header":
        # Ignore clicks on the mute header separator
        await query.answer("Use the buttons below to set your mute preference")
    
    elif data == "show_regions":
        # Show region selection list with instant visual feedback
        await show_region_selection(query, user_id)
    
    
    elif data.startswith("set_mute_"):
        # DEPRECATED: Old mute handler - redirect to new system
        await query.answer("⚠️ Please use the updated notification settings with separate Manual and Auto-Mute controls.", show_alert=True)
        # Redirect to new notification settings
        await query.edit_message_text(
            "📍 **Updated Notification Settings**\n\nWe've improved the notification system with separate controls for:\n• **Manual Mute:** Immediate muting\n• **Auto-Mute:** Settings for after orders\n\nUse 'Mute Notifications' to access the new interface.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔔 New Notification Settings", callback_data="change_region")], [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]]),
            parse_mode="Markdown"
        )
    
    elif data == "manual_mute_menu":
        # Show manual mute duration selector (dropdown-style sub-menu)
        # MUST come BEFORE manual_mute_ startswith handler
        await query.answer()
        print(f"🔍 DEBUG: Showing manual mute menu for user {user_id}")
        
        buttons = []
        # Duration options in compact rows
        row1 = [InlineKeyboardButton(f"{d}d", callback_data=f"manual_mute_{d}") for d in [1, 2, 3, 4]]
        row2 = [InlineKeyboardButton(f"{d}d", callback_data=f"manual_mute_{d}") for d in [5, 6, 7, 8]]
        buttons.append(row1)
        buttons.append(row2)
        
        buttons.append([InlineKeyboardButton("🔙 Back", callback_data="change_region")])
        
        await safe_edit_or_replace_message(
            query,
            "🔕 **Manual Mute**\n\nImmediately mute notifications for how long?",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    elif data == "auto_mute_menu":
        # Show auto-mute duration selector (dropdown-style sub-menu)
        # MUST come BEFORE auto_mute_ startswith handler
        await query.answer()
        current_settings = user_reup_settings.get(user_id, {'mute_days': 1})
        current_days = current_settings.get('mute_days', 1)
        print(f"🔍 DEBUG: Showing auto-mute menu for user {user_id}, current setting: {current_days}d")
        
        buttons = []
        # Duration options with checkmark for current selection
        row1 = [InlineKeyboardButton(f"{'✅ ' if d == current_days else ''}{d}d", callback_data=f"auto_mute_{d}") for d in [1, 2, 3, 4]]
        row2 = [InlineKeyboardButton(f"{'✅ ' if d == current_days else ''}{d}d", callback_data=f"auto_mute_{d}") for d in [5, 6, 7, 8]]
        row3 = [InlineKeyboardButton(f"{'✅ ' if d == current_days else ''}{d}d", callback_data=f"auto_mute_{d}") for d in [9, 10, 11, 12]]
        buttons.append(row1)
        buttons.append(row2)
        buttons.append(row3)
        
        buttons.append([InlineKeyboardButton("🔙 Back", callback_data="change_region")])
        
        await safe_edit_or_replace_message(
            query,
            f"⚙️ **Auto-Mute After Orders**\n\nCurrent: {current_days}d\n\nHow long to mute after placing orders?",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    elif data.startswith("manual_mute_"):
        # Manual mute control (immediate action only) - apply and redirect to clean interface
        await query.answer()
        mute_setting = data.replace("manual_mute_", "")
        mute_days = int(mute_setting)
        print(f"🔍 DEBUG: Manual mute handler - setting {mute_days} days for user {user_id}")
        
        if mute_days == 0:
            # Remove any existing manual mute
            if user_id in user_notification_mutes:
                del user_notification_mutes[user_id]
            print(f"🔔 User {user_id} removed manual mute")
        else:
            # Apply manual mute immediately for the selected duration
            mute_until = datetime.now() + timedelta(days=mute_days)
            user_notification_mutes[user_id] = mute_until
            print(f"🔕 User {user_id} manually muted until {mute_until} ({mute_days} days)")
        
        save_bot_data()  # Save manual mute changes
        
        # Redirect back to main clean settings screen
        current_user_region = user_regions.get(user_id, "Not Set")
        current_settings = user_reup_settings.get(user_id, {'mute_days': 1, 'auto_alerts': True})
        auto_mute_days = current_settings.get('mute_days', 1)
        auto_alerts_enabled = current_settings.get('auto_alerts', True)
        currently_muted = is_user_muted(user_id)
        
        mute_status = "Not muted"
        if currently_muted and user_id in user_notification_mutes:
            mute_until = user_notification_mutes[user_id]
            time_left = mute_until - datetime.now()
            hours_left = int(time_left.total_seconds() / 3600)
            if hours_left > 24:
                days_left = int(hours_left / 24)
                mute_status = f"Muted ({days_left}d left)"
            else:
                mute_status = f"Muted ({hours_left}h left)"
        
        # Build clean toggle interface buttons
        buttons = []
        if current_user_region != "Not Set":
            buttons.append([InlineKeyboardButton(f"📍 Region: {current_user_region} [Change]", callback_data="show_regions")])
        else:
            buttons.append([InlineKeyboardButton("📍 Select Your Region", callback_data="show_regions")])
        
        if currently_muted:
            buttons.append([
                InlineKeyboardButton("🔕 Manual Mute", callback_data="info_manual_mute"),
                InlineKeyboardButton("[Remove Mute]", callback_data="manual_mute_0")
            ])
        else:
            buttons.append([
                InlineKeyboardButton("🔕 Manual Mute", callback_data="info_manual_mute"),
                InlineKeyboardButton("[Set Duration ▼]", callback_data="manual_mute_menu")
            ])
        
        auto_mute_toggle_row = [InlineKeyboardButton("⚙️ Auto-Mute After Orders", callback_data="info_auto_mute")]
        auto_mute_toggle_row.append(InlineKeyboardButton(f"[{auto_mute_days}d ▼]", callback_data="auto_mute_menu"))
        buttons.append(auto_mute_toggle_row)
        
        alerts_toggle_row = [InlineKeyboardButton("📲 Auto-Alerts", callback_data="info_auto_alerts")]
        alerts_toggle_row.append(InlineKeyboardButton(f"[✅ ON]" if auto_alerts_enabled else "[OFF]", callback_data="auto_alerts_toggle"))
        buttons.append(alerts_toggle_row)
        
        buttons.append([InlineKeyboardButton("ℹ️ What do these do?", callback_data="notif_info_expand")])
        buttons.append([InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")])
        
        settings_text = (
            f"📍 **Notification Settings**\n\n"
            f"**Current Status:**\n"
            f"• Region: {current_user_region}\n"
            f"• Muted: {mute_status}\n"
            f"• Auto-mute: {auto_mute_days} day{'s' if auto_mute_days != 1 else ''}\n"
            f"• Auto-alerts: {'ON' if auto_alerts_enabled else 'OFF'}"
        )
        
        await safe_edit_or_replace_message(
            query,
            settings_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    elif data.startswith("auto_mute_"):
        # Auto-mute preference setting (for after orders only) - save and redirect to clean interface
        await query.answer()
        mute_setting = data.replace("auto_mute_", "")
        auto_mute_days = int(mute_setting)
        print(f"🔍 DEBUG: Auto-mute handler - setting {auto_mute_days} days for user {user_id}")
        
        # Get current settings to preserve auto_alerts
        current_settings = user_reup_settings.get(user_id, {'auto_alerts': True})
        auto_alerts_enabled = current_settings.get('auto_alerts', True)
        
        # Update auto-mute preference without affecting current manual mute status or auto_alerts
        user_reup_settings[user_id] = {'mute_days': auto_mute_days, 'auto_alerts': auto_alerts_enabled}
        save_bot_data()  # Save auto-mute preference
        print(f"⚙️ User {user_id} set auto-mute preference to {auto_mute_days} days")
        
        # Redirect back to main clean settings screen
        current_user_region = user_regions.get(user_id, "Not Set")
        currently_muted = is_user_muted(user_id)
        mute_status = "Not muted"
        if currently_muted and user_id in user_notification_mutes:
            mute_until = user_notification_mutes[user_id]
            time_left = mute_until - datetime.now()
            hours_left = int(time_left.total_seconds() / 3600)
            if hours_left > 24:
                days_left = int(hours_left / 24)
                mute_status = f"Muted ({days_left}d left)"
            else:
                mute_status = f"Muted ({hours_left}h left)"
        
        # Build clean toggle interface buttons
        buttons = []
        if current_user_region != "Not Set":
            buttons.append([InlineKeyboardButton(f"📍 Region: {current_user_region} [Change]", callback_data="show_regions")])
        else:
            buttons.append([InlineKeyboardButton("📍 Select Your Region", callback_data="show_regions")])
        
        if currently_muted:
            buttons.append([
                InlineKeyboardButton("🔕 Manual Mute", callback_data="info_manual_mute"),
                InlineKeyboardButton("[Remove Mute]", callback_data="manual_mute_0")
            ])
        else:
            buttons.append([
                InlineKeyboardButton("🔕 Manual Mute", callback_data="info_manual_mute"),
                InlineKeyboardButton("[Set Duration ▼]", callback_data="manual_mute_menu")
            ])
        
        auto_mute_toggle_row = [InlineKeyboardButton("⚙️ Auto-Mute After Orders", callback_data="info_auto_mute")]
        auto_mute_toggle_row.append(InlineKeyboardButton(f"[{auto_mute_days}d ▼]", callback_data="auto_mute_menu"))
        buttons.append(auto_mute_toggle_row)
        
        alerts_toggle_row = [InlineKeyboardButton("📲 Auto-Alerts", callback_data="info_auto_alerts")]
        alerts_toggle_row.append(InlineKeyboardButton(f"[✅ ON]" if auto_alerts_enabled else "[OFF]", callback_data="auto_alerts_toggle"))
        buttons.append(alerts_toggle_row)
        
        buttons.append([InlineKeyboardButton("ℹ️ What do these do?", callback_data="notif_info_expand")])
        buttons.append([InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")])
        
        settings_text = (
            f"📍 **Notification Settings**\n\n"
            f"**Current Status:**\n"
            f"• Region: {current_user_region}\n"
            f"• Muted: {mute_status}\n"
            f"• Auto-mute: {auto_mute_days} day{'s' if auto_mute_days != 1 else ''}\n"
            f"• Auto-alerts: {'ON' if auto_alerts_enabled else 'OFF'}"
        )
        
        await safe_edit_or_replace_message(
            query,
            settings_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    elif data == "manual_header":
        # Section header for manual mute - just acknowledge with helpful tip
        await query.answer("💡 This is the Manual Mute section - click the day buttons below to mute immediately", show_alert=True)
    
    elif data == "auto_header":
        # Section header for auto-mute - just acknowledge with helpful tip  
        await query.answer("💡 This is the Auto-Mute section - click the day buttons below to set your preference for after orders", show_alert=True)
    
    elif data == "alerts_header":
        # Section header for auto-alerts - just acknowledge with helpful tip  
        await query.answer("💡 This is the Auto-Alerts section - toggle ON/OFF to control location notifications when driver enters your region", show_alert=True)
    
    # =================== Product Editor Handlers ===================
    elif data.startswith("edit_category_"):
        # Show products in selected category for editing
        await query.answer()
        
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await query.answer("❌ Access denied - Admin only", show_alert=True)
            return
        category = data.replace("edit_category_", "")
        
        # Ensure category is loaded (lazy load if not already cached)
        get_category_products(category, fallback_products)
        
        if category not in fallback_products:
            await query.edit_message_text("❌ Category not found.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="admin_edit_products")]]))
            return
        
        products = fallback_products[category]
        product_buttons = []
        
        for i, product in enumerate(products):
            # Get price range for display
            if isinstance(product.get('prices'), list) and product['prices']:
                prices = product['prices']
                # Extract prices from strings like "🎱 $35 (3.5g)" -> $35
                price_nums = []
                for price_str in prices:
                    if '$' in price_str:
                        try:
                            price_part = price_str.split('$')[1].split()[0]
                            price_nums.append(int(price_part))
                        except:
                            pass
                if price_nums:
                    min_price = min(price_nums)
                    max_price = max(price_nums)
                    price_range = f"${min_price}-${max_price}" if min_price != max_price else f"${min_price}"
                else:
                    price_range = "N/A"
            else:
                price_range = "N/A"
            
            # Status indicators
            star_rating = product.get('grade', '⭐')
            visibility = "👁️" if product.get('visible', True) else "🙈"
            availability = "✅" if not product.get('disabled', False) else "❌"
            
            button_text = f"{star_rating} {product['name'][:20]}" + ("..." if len(product['name']) > 20 else "")
            button_text += f" {price_range} {visibility}{availability}"
            
            product_buttons.append([InlineKeyboardButton(
                button_text,
                callback_data=f"edit_product_{category}_{i}"
            )])
        
        product_buttons.append([InlineKeyboardButton("🔙 Back", callback_data="admin_edit_products")])
        
        await query.edit_message_text(
            f"✏️ **Edit {category} Products**\n\n"
            f"Select a product to edit:\n\n"
            f"**Legend:**\n"
            f"⭐ = Star rating\n"
            f"👁️/🙈 = Visible/Hidden\n"
            f"✅/❌ = Enabled/Disabled\n\n"
            f"**Products ({len(products)}):**",
            reply_markup=InlineKeyboardMarkup(product_buttons),
            parse_mode="Markdown"
        )
    
    elif data.startswith("edit_product_"):
        # Show edit options for specific product
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await query.answer("❌ Access denied - Admin only", show_alert=True)
            return
        parts = data.replace("edit_product_", "").rsplit("_", 1)
        
        if len(parts) != 2:
            await query.answer("❌ Invalid product selection", show_alert=True)
            return
        
        category = parts[0]
        try:
            product_index = int(parts[1])
        except ValueError:
            await query.answer("❌ Invalid product index", show_alert=True)
            return
        
        if category not in fallback_products or product_index >= len(fallback_products[category]):
            await query.answer("❌ Product not found", show_alert=True)
            return
        
        product = fallback_products[category][product_index]
        
        # Store edit session
        product_edit_state[user_id] = {
            'category': category,
            'product_index': product_index,
            'original_product': product.copy()  # Keep backup
        }
        
        # Build edit options
        edit_buttons = [
            [InlineKeyboardButton("✏️ Edit Name", callback_data=f"edit_name_{category}_{product_index}")],
            [InlineKeyboardButton("📝 Edit Description", callback_data=f"edit_description_{category}_{product_index}")],
            [InlineKeyboardButton("⭐ Change Star Rating", callback_data=f"edit_rating_{category}_{product_index}")],
            [InlineKeyboardButton("💰 Edit Prices", callback_data=f"edit_prices_{category}_{product_index}")],
            [InlineKeyboardButton("⚙️ Limit Quantities", callback_data=f"edit_limit_quantities_{category}_{product_index}")],
            [InlineKeyboardButton("👁️ Toggle Visibility", callback_data=f"toggle_visibility_{category}_{product_index}")],
            [InlineKeyboardButton("❌ Toggle Availability", callback_data=f"toggle_availability_{category}_{product_index}")],
            [InlineKeyboardButton("🔙 Back to Category", callback_data=f"edit_category_{category}")]
        ]
        
        # Display current product info
        status_icons = []
        if product.get('visible', True):
            status_icons.append("👁️ Visible")
        else:
            status_icons.append("🙈 Hidden")
            
        if not product.get('disabled', False):
            status_icons.append("✅ Available")
        else:
            status_icons.append("❌ Disabled")
        
        status_text = " • ".join(status_icons)
        
        price_info = "No prices set"
        if isinstance(product.get('prices'), list) and product['prices']:
            price_count = len(product['prices'])
            price_info = f"{price_count} price tier{'s' if price_count != 1 else ''}"
        
        # Get description info (safe for Markdown)
        description_info = "No description"
        if product.get('short_description'):
            desc_text = product['short_description']
            # Escape potential Markdown characters for safe display
            safe_desc = desc_text.replace('`', '\\`').replace('*', '\\*').replace('_', '\\_')
            description_info = f"`{safe_desc[:50]}{'...' if len(safe_desc) > 50 else ''}`"

        await query.edit_message_text(
            f"✏️ **Editing: {product['name']}**\n\n"
            f"**Current Settings:**\n"
            f"⭐ **Rating:** {product.get('grade', 'Not set')}\n"
            f"📝 **Description:** {description_info}\n"
            f"💰 **Prices:** {price_info}\n"
            f"📊 **Status:** {status_text}\n\n"
            f"**Choose what to edit:**",
            reply_markup=InlineKeyboardMarkup(edit_buttons),
            parse_mode="Markdown"
        )
    
    elif data.startswith("edit_name_") or data.startswith("edit_description_") or data.startswith("edit_rating_") or data.startswith("edit_prices_") or data.startswith("edit_limit_quantities_") or data.startswith("toggle_visibility_") or data.startswith("toggle_availability_"):
        # Handle various product field edits
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await query.answer("❌ Access denied - Admin only", show_alert=True)
            return
        
        if data.startswith("edit_name_"):
            parts = data.replace("edit_name_", "").rsplit("_", 1)
            edit_type = "name"
        elif data.startswith("edit_description_"):
            parts = data.replace("edit_description_", "").rsplit("_", 1)
            edit_type = "description"
        elif data.startswith("edit_rating_"):
            parts = data.replace("edit_rating_", "").rsplit("_", 1)
            edit_type = "rating"
        elif data.startswith("edit_prices_"):
            parts = data.replace("edit_prices_", "").rsplit("_", 1)
            edit_type = "prices"
        elif data.startswith("edit_limit_quantities_"):
            parts = data.replace("edit_limit_quantities_", "").rsplit("_", 1)
            edit_type = "limit_quantities"
        elif data.startswith("toggle_visibility_"):
            parts = data.replace("toggle_visibility_", "").rsplit("_", 1)
            edit_type = "visibility"
        elif data.startswith("toggle_availability_"):
            parts = data.replace("toggle_availability_", "").rsplit("_", 1)
            edit_type = "availability"
        
        if len(parts) != 2:
            await query.answer("❌ Invalid selection", show_alert=True)
            return
        
        category = parts[0]
        try:
            product_index = int(parts[1])
        except ValueError:
            await query.answer("❌ Invalid product index", show_alert=True)
            return
        
        if category not in fallback_products or product_index >= len(fallback_products[category]):
            await query.answer("❌ Product not found", show_alert=True)
            return
        
        product = fallback_products[category][product_index]
        
        if edit_type == "rating":
            # Show star rating selector
            rating_buttons = []
            current_rating = product.get('grade', '⭐')
            
            for stars in range(1, 6):  # Support 1-5 star ratings
                star_display = "⭐" * stars
                button_text = f"{'✅ ' if current_rating == star_display else ''}{star_display} ({stars} star{'s' if stars != 1 else ''})"
                rating_buttons.append([InlineKeyboardButton(
                    button_text,
                    callback_data=f"save_rating_{category}_{product_index}_{stars}"
                )])
            
            rating_buttons.append([InlineKeyboardButton("🔙 Back", callback_data=f"edit_product_{category}_{product_index}")])
            
            await query.edit_message_text(
                f"⭐ **Change Star Rating**\n\n"
                f"**Product:** {product['name']}\n"
                f"**Current Rating:** {current_rating}\n\n"
                f"**Select new rating:**",
                reply_markup=InlineKeyboardMarkup(rating_buttons),
                parse_mode="Markdown"
            )
        
        elif edit_type == "visibility":
            # Toggle visibility
            current_visible = product.get('visible', True)
            fallback_products[category][product_index]['visible'] = not current_visible
            save_bot_data()  # Save changes immediately
            
            new_status = "Visible" if not current_visible else "Hidden"
            await query.answer(f"✅ Product is now {new_status}!", show_alert=True)
            
            # Refresh the product edit screen properly (without modifying query.data)
            # Build edit options again
            edit_buttons = [
                [InlineKeyboardButton("✏️ Edit Name", callback_data=f"edit_name_{category}_{product_index}")],
                [InlineKeyboardButton("📝 Edit Description", callback_data=f"edit_description_{category}_{product_index}")],
                [InlineKeyboardButton("⭐ Change Star Rating", callback_data=f"edit_rating_{category}_{product_index}")],
                [InlineKeyboardButton("💰 Edit Prices", callback_data=f"edit_prices_{category}_{product_index}")],
                [InlineKeyboardButton("⚙️ Limit Quantities", callback_data=f"edit_limit_quantities_{category}_{product_index}")],
                [InlineKeyboardButton("👁️ Toggle Visibility", callback_data=f"toggle_visibility_{category}_{product_index}")],
                [InlineKeyboardButton("❌ Toggle Availability", callback_data=f"toggle_availability_{category}_{product_index}")],
                [InlineKeyboardButton("🔙 Back to Category", callback_data=f"edit_category_{category}")]
            ]
            
            # Display current product info with updated status
            status_icons = []
            if fallback_products[category][product_index].get('visible', True):
                status_icons.append("👁️ Visible")
            else:
                status_icons.append("🙈 Hidden")
                
            if not fallback_products[category][product_index].get('disabled', False):
                status_icons.append("✅ Available")
            else:
                status_icons.append("❌ Disabled")
            
            status_text = " • ".join(status_icons)
            
            price_info = "No prices set"
            if isinstance(product.get('prices'), list) and product['prices']:
                price_count = len(product['prices'])
                price_info = f"{price_count} price tier{'s' if price_count != 1 else ''}"
            
            # Get description info (safe for Markdown)
            description_info = "No description"
            if product.get('short_description'):
                desc_text = product['short_description']
                # Escape potential Markdown characters for safe display
                safe_desc = desc_text.replace('`', '\\`').replace('*', '\\*').replace('_', '\\_')
                description_info = f"`{safe_desc[:50]}{'...' if len(safe_desc) > 50 else ''}`"

            await query.edit_message_text(
                f"✏️ **Editing: {product['name']}**\n\n"
                f"**Current Settings:**\n"
                f"⭐ **Rating:** {product.get('grade', 'Not set')}\n"
                f"📝 **Description:** {description_info}\n"
                f"💰 **Prices:** {price_info}\n"
                f"📊 **Status:** {status_text}\n\n"
                f"🎯 **Select what to edit:**",
                reply_markup=InlineKeyboardMarkup(edit_buttons),
                parse_mode="Markdown"
            )
        
        elif edit_type == "availability":
            # Toggle availability (disabled status)
            current_disabled = product.get('disabled', False)
            new_disabled = not current_disabled
            
            # Update in memory first
            fallback_products[category][product_index]['disabled'] = new_disabled
            
            # Save directly to database with targeted update
            success = update_product_availability(category, product_index, new_disabled)
            
            if success:
                new_status = "Disabled" if new_disabled else "Enabled"
                await query.answer(f"✅ Product is now {new_status}!", show_alert=True)
            else:
                # Revert in-memory change if database save failed
                fallback_products[category][product_index]['disabled'] = current_disabled
                await query.answer("❌ Failed to save changes to database!", show_alert=True)
                return
            
            # Refresh the product edit screen properly (without modifying query.data)
            # Build edit options again
            edit_buttons = [
                [InlineKeyboardButton("✏️ Edit Name", callback_data=f"edit_name_{category}_{product_index}")],
                [InlineKeyboardButton("📝 Edit Description", callback_data=f"edit_description_{category}_{product_index}")],
                [InlineKeyboardButton("⭐ Change Star Rating", callback_data=f"edit_rating_{category}_{product_index}")],
                [InlineKeyboardButton("💰 Edit Prices", callback_data=f"edit_prices_{category}_{product_index}")],
                [InlineKeyboardButton("⚙️ Limit Quantities", callback_data=f"edit_limit_quantities_{category}_{product_index}")],
                [InlineKeyboardButton("👁️ Toggle Visibility", callback_data=f"toggle_visibility_{category}_{product_index}")],
                [InlineKeyboardButton("❌ Toggle Availability", callback_data=f"toggle_availability_{category}_{product_index}")],
                [InlineKeyboardButton("🔙 Back to Category", callback_data=f"edit_category_{category}")]
            ]
            
            # Display current product info with updated status
            status_icons = []
            if fallback_products[category][product_index].get('visible', True):
                status_icons.append("👁️ Visible")
            else:
                status_icons.append("🙈 Hidden")
                
            if not fallback_products[category][product_index].get('disabled', False):
                status_icons.append("✅ Available")
            else:
                status_icons.append("❌ Disabled")
            
            status_text = " • ".join(status_icons)
            
            price_info = "No prices set"
            if isinstance(product.get('prices'), list) and product['prices']:
                price_count = len(product['prices'])
                price_info = f"{price_count} price tier{'s' if price_count != 1 else ''}"
            
            # Get description info (safe for Markdown)
            description_info = "No description"
            if product.get('short_description'):
                desc_text = product['short_description']
                # Escape potential Markdown characters for safe display
                safe_desc = desc_text.replace('`', '\\`').replace('*', '\\*').replace('_', '\\_')
                description_info = f"`{safe_desc[:50]}{'...' if len(safe_desc) > 50 else ''}`"

            await query.edit_message_text(
                f"✏️ **Editing: {product['name']}**\n\n"
                f"**Current Settings:**\n"
                f"⭐ **Rating:** {product.get('grade', 'Not set')}\n"
                f"📝 **Description:** {description_info}\n"
                f"💰 **Prices:** {price_info}\n"
                f"📊 **Status:** {status_text}\n\n"
                f"🎯 **Select what to edit:**",
                reply_markup=InlineKeyboardMarkup(edit_buttons),
                parse_mode="Markdown"
            )
        
        elif edit_type == "name":
            # Set up name editing state for text input
            product_edit_state[user_id] = {
                'category': category,
                'product_index': product_index,
                'field': 'name',
                'original_product': product.copy()
            }
            
            await query.edit_message_text(
                f"✏️ **Edit Product Name**\n\n"
                f"**Current Name:** {product['name']}\n\n"
                f"💬 **Type the new name below:**\n"
                f"(Send your message in the chat)",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("❌ Cancel", callback_data=f"edit_product_{category}_{product_index}")]
                ]),
                parse_mode="Markdown"
            )
        
        elif edit_type == "description":
            # Set up description editing state for text input
            product_edit_state[user_id] = {
                'category': category,
                'product_index': product_index,
                'field': 'description',
                'original_product': product.copy()
            }
            
            current_desc = product.get('short_description', '')
            # Escape Markdown characters for safe display
            safe_current = current_desc.replace('`', '\\`').replace('*', '\\*').replace('_', '\\_') if current_desc else ''
            desc_display = f"`{safe_current}`" if safe_current else "*No description set*"
            
            await query.edit_message_text(
                f"📝 **Edit Product Description**\n\n"
                f"**Current Description:** {desc_display}\n\n"
                f"💬 **Type the new description below:**\n"
                f"(Max 200 characters - send your message in the chat)\n\n"
                f"💡 **Examples:**\n"
                f"• `Premium quality indica strain`\n"
                f"• `Sweet fruity flavor with relaxing effects`\n"
                f"• `High potency cartridge - lab tested`",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("❌ Cancel", callback_data=f"edit_product_{category}_{product_index}")]
                ]),
                parse_mode="Markdown"
            )
        
        elif edit_type == "limit_quantities":
            # Show quantity limiter interface (same as product creation)
            await query.answer()
            await show_quantity_limiter(query, None, user_id, mode='edit', product_data=product, category_override=category, product_index_override=product_index)
        
        elif edit_type == "prices":
            # Show price editing interface
            current_prices = product.get('prices', [])
            
            # Store price editing session  
            product_edit_state[user_id] = {
                'category': category,
                'product_index': product_index,
                'field': 'prices',
                'original_product': product.copy()
            }
            
            price_buttons = []
            
            # Show existing price tiers with edit/delete options
            if current_prices:
                # Show all price tiers (no arbitrary limit) with pagination info
                max_tiers_shown = 15  # Increased from 10 for better usability
                total_tiers = len(current_prices)
                tiers_to_show = current_prices[:max_tiers_shown]
                
                header_text = f"📋 Current Price Tiers ({total_tiers})"
                if total_tiers > max_tiers_shown:
                    header_text += f" - Showing first {max_tiers_shown}"
                
                price_buttons.append([InlineKeyboardButton(header_text, callback_data="price_info")])
                
                for i, price_line in enumerate(tiers_to_show):
                    # Extract price from line for display
                    price_match = re.search(r'\$([0-9,]+)', price_line)
                    price_display = f"${price_match.group(1)}" if price_match else "No price"
                    
                    # Truncate long lines for button display
                    display_text = price_line[:35] + "..." if len(price_line) > 35 else price_line
                    
                    price_buttons.append([
                        InlineKeyboardButton(f"✏️ {display_text}", callback_data=f"edit_price_tier_{category}_{product_index}_{i}"),
                        InlineKeyboardButton("❌", callback_data=f"delete_price_tier_{category}_{product_index}_{i}")
                    ])
                
                if total_tiers > max_tiers_shown:
                    price_buttons.append([InlineKeyboardButton(f"⚠️ {total_tiers - max_tiers_shown} more tiers (edit via text)", callback_data="price_info")])
            
            # Management options
            price_buttons.extend([
                [InlineKeyboardButton("➕ Add New Price Tier", callback_data=f"add_price_tier_{category}_{product_index}")],
                [InlineKeyboardButton("🔄 Reset to Preset Prices", callback_data=f"reset_prices_{category}_{product_index}")],
                [InlineKeyboardButton("🔙 Back to Product Edit", callback_data=f"edit_product_{category}_{product_index}")]
            ])
            
            price_count_text = f"{len(current_prices)} price tier{'s' if len(current_prices) != 1 else ''}" if current_prices else "No prices set"
            
            # Safe Markdown escaping for product name
            safe_product_name = product['name'].replace('`', '\\`').replace('*', '\\*').replace('_', '\\_')
            
            await query.edit_message_text(
                f"💰 **Edit Prices: {safe_product_name}**\n\n"
                f"**Current Status:** {price_count_text}\n\n"
                f"**Options:**\n"
                f"• ✏️ Edit existing price tiers\n"
                f"• ❌ Delete price tiers\n" 
                f"• ➕ Add new price tiers\n"
                f"• 🔄 Reset to category presets\n\n"
                f"**Select an action:**",
                reply_markup=InlineKeyboardMarkup(price_buttons),
                parse_mode="Markdown"
            )
    
    elif data.startswith("save_rating_"):
        # Handle saving star rating changes
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await query.answer("❌ Access denied - Admin only", show_alert=True)
            return
        parts = data.replace("save_rating_", "").rsplit("_", 1)
        
        if len(parts) != 2:
            await query.answer("❌ Invalid rating selection", show_alert=True)
            return
        
        category_and_index = parts[0]
        try:
            stars = int(parts[1])
            category, product_index = category_and_index.rsplit("_", 1)
            product_index = int(product_index)
        except ValueError:
            await query.answer("❌ Invalid selection", show_alert=True)
            return
        
        if category not in fallback_products or product_index >= len(fallback_products[category]) or stars < 1 or stars > 5:
            await query.answer("❌ Invalid product or rating", show_alert=True)
            return
        
        # Update star rating
        new_rating = "⭐" * stars
        old_rating = fallback_products[category][product_index].get('grade', 'Not set')
        fallback_products[category][product_index]['grade'] = new_rating
        save_bot_data()  # Save changes immediately
        
        await query.answer(f"✅ Rating changed from {old_rating} to {new_rating}!", show_alert=True)
        
        # Return to product edit screen
        await query.edit_message_text("🔄 Saving changes...", reply_markup=None)
        # Simulate clicking the edit product button to refresh the view
        new_query = query
        new_query.data = f"edit_product_{category}_{product_index}"
        return await handle_menu_callback(update, context)
    
    elif data.startswith("edit_toggle_qty_"):
        # Handle quantity toggle during product editing
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await query.answer("❌ Access denied - Admin only", show_alert=True)
            return
        
        # Parse callback data: edit_toggle_qty_{category}_{product_index}_{qty_key}
        parts = data.replace("edit_toggle_qty_", "").rsplit("_", 1)
        if len(parts) != 2:
            await query.answer("❌ Invalid selection", show_alert=True)
            return
        
        category_and_index = parts[0]
        qty_key = parts[1]
        
        try:
            category, product_index = category_and_index.rsplit("_", 1)
            product_index = int(product_index)
        except ValueError:
            await query.answer("❌ Invalid selection", show_alert=True)
            return
        
        if category not in fallback_products or product_index >= len(fallback_products[category]):
            await query.answer("❌ Product not found", show_alert=True)
            return
        
        product = fallback_products[category][product_index]
        
        # Initialize disabled_quantities if not exists
        if 'disabled_quantities' not in product:
            product['disabled_quantities'] = []
        
        # Toggle the quantity
        if qty_key in product['disabled_quantities']:
            product['disabled_quantities'].remove(qty_key)
        else:
            product['disabled_quantities'].append(qty_key)
        
        # Save to database immediately
        update_product_in_database(category, product_index, product)
        
        # Refresh the quantity limiter display
        await query.answer()
        await show_quantity_limiter(query, None, user_id, mode='edit', product_data=product, category_override=category, product_index_override=product_index)
    
    elif data.startswith("edit_price_tier_") or data.startswith("delete_price_tier_") or data.startswith("add_price_tier_") or data.startswith("reset_prices_"):
        # Handle price editing operations
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await query.answer("❌ Access denied - Admin only", show_alert=True)
            return
        
        if data.startswith("edit_price_tier_"):
            # Edit individual price tier - BUTTON-BASED INTERFACE
            parts = data.replace("edit_price_tier_", "").rsplit("_", 1)
            if len(parts) != 2:
                await query.answer("❌ Invalid price tier", show_alert=True)
                return
            
            category_and_index = parts[0].rsplit("_", 1)
            if len(category_and_index) != 2:
                await query.answer("❌ Invalid selection", show_alert=True)
                return
            
            category = category_and_index[0]
            try:
                product_index = int(category_and_index[1])
                tier_index = int(parts[1])
            except ValueError:
                await query.answer("❌ Invalid indices", show_alert=True)
                return
            
            if category not in fallback_products or product_index >= len(fallback_products[category]):
                await query.answer("❌ Product not found", show_alert=True)
                return
            
            product = fallback_products[category][product_index]
            current_prices = product.get('prices', [])
            
            if tier_index >= len(current_prices):
                await query.answer("❌ Price tier not found", show_alert=True)
                return
            
            current_tier = current_prices[tier_index]
            
            # Parse the existing price tier to extract current price
            price_match = re.search(r'\$([0-9,]+)', current_tier)
            current_price = price_match.group(1) if price_match else "0"
            
            # Set up price tier editing state with button-based flow
            product_edit_state[user_id] = {
                'category': category,
                'product_index': product_index,
                'field': 'price_tier_edit',
                'tier_index': tier_index,
                'current_tier_string': current_tier,
                'original_product': product.copy()
            }
            
            # Safe Markdown escaping
            safe_product_name = product['name'].replace('`', '\\`').replace('*', '\\*').replace('_', '\\_')
            safe_current_tier = current_tier.replace('`', '\\`').replace('*', '\\*').replace('_', '\\_')
            
            # Show button interface instead of text input
            await query.edit_message_text(
                f"💰 **Edit Price**\n\n"
                f"**Product:** {safe_product_name}\n"
                f"**Price Tier:** `{safe_current_tier}`\n\n"
                f"**Current Price:** ${current_price}\n\n"
                f"Click the button below to enter a new price:",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("💬 Type New Price", callback_data=f"prodinputprice_type_{tier_index}")],
                    [InlineKeyboardButton("❌ Cancel", callback_data=f"edit_prices_{category}_{product_index}")]
                ]),
                parse_mode="Markdown"
            )
        
        elif data.startswith("delete_price_tier_"):
            # Delete price tier with confirmation
            parts = data.replace("delete_price_tier_", "").rsplit("_", 1)
            if len(parts) != 2:
                await query.answer("❌ Invalid price tier", show_alert=True)
                return
            
            category_and_index = parts[0].rsplit("_", 1)
            if len(category_and_index) != 2:
                await query.answer("❌ Invalid selection", show_alert=True)
                return
            
            category = category_and_index[0]
            try:
                product_index = int(category_and_index[1])
                tier_index = int(parts[1])
            except ValueError:
                await query.answer("❌ Invalid indices", show_alert=True)
                return
            
            if category not in fallback_products or product_index >= len(fallback_products[category]):
                await query.answer("❌ Product not found", show_alert=True)
                return
            
            product = fallback_products[category][product_index]
            current_prices = product.get('prices', [])
            
            if tier_index >= len(current_prices):
                await query.answer("❌ Price tier not found", show_alert=True)
                return
            
            tier_to_delete = current_prices[tier_index]
            
            # Safe Markdown escaping
            safe_product_name = product['name'].replace('`', '\\`').replace('*', '\\*').replace('_', '\\_')
            safe_tier_to_delete = tier_to_delete.replace('`', '\\`').replace('*', '\\*').replace('_', '\\_')
            
            await query.edit_message_text(
                f"⚠️ **Confirm Deletion**\n\n"
                f"**Product:** {safe_product_name}\n"
                f"**Delete Price Tier:** `{safe_tier_to_delete}`\n\n"
                f"❗ **This action cannot be undone!**\n\n"
                f"Are you sure you want to delete this price tier?",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("❌ Yes, Delete", callback_data=f"confirm_delete_tier_{category}_{product_index}_{tier_index}")],
                    [InlineKeyboardButton("🔙 Cancel", callback_data=f"edit_prices_{category}_{product_index}")]
                ]),
                parse_mode="Markdown"
            )
        
        elif data.startswith("add_price_tier_"):
            # Add new price tier
            parts = data.replace("add_price_tier_", "").rsplit("_", 1)
            if len(parts) != 2:
                await query.answer("❌ Invalid request", show_alert=True)
                return
            
            category = parts[0]
            try:
                product_index = int(parts[1])
            except ValueError:
                await query.answer("❌ Invalid product index", show_alert=True)
                return
            
            if category not in fallback_products or product_index >= len(fallback_products[category]):
                await query.answer("❌ Product not found", show_alert=True)
                return
            
            product = fallback_products[category][product_index]
            
            # Set up add price tier state
            product_edit_state[user_id] = {
                'category': category,
                'product_index': product_index,
                'field': 'price_tier_add',
                'original_product': product.copy()
            }
            
            # Safe Markdown escaping
            safe_product_name = product['name'].replace('`', '\\`').replace('*', '\\*').replace('_', '\\_')
            
            await query.edit_message_text(
                f"➕ **Add New Price Tier**\n\n"
                f"**Product:** {safe_product_name}\n\n"
                f"💬 **Type the new price tier below:**\n"
                f"(Send your message in the chat)\n\n"
                f"💡 **Examples:**\n"
                f"• `8th 🎱 $45`\n"
                f"• `1pc $30`\n"
                f"• `Quarter 🪙 $85`\n"
                f"• `Half 🥝 $160`\n\n"
                f"📝 **Format:** quantity + emoji + price",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("❌ Cancel", callback_data=f"edit_prices_{category}_{product_index}")]
                ]),
                parse_mode="Markdown"
            )
        
        elif data.startswith("reset_prices_"):
            # Reset to preset prices with confirmation
            parts = data.replace("reset_prices_", "").rsplit("_", 1)
            if len(parts) != 2:
                await query.answer("❌ Invalid request", show_alert=True)
                return
            
            category = parts[0]
            try:
                product_index = int(parts[1])
            except ValueError:
                await query.answer("❌ Invalid product index", show_alert=True)
                return
            
            if category not in fallback_products or product_index >= len(fallback_products[category]):
                await query.answer("❌ Product not found", show_alert=True)
                return
            
            product = fallback_products[category][product_index]
            
            await query.edit_message_text(
                f"🔄 **Reset to Preset Prices**\n\n"
                f"**Product:** {product['name']}\n"
                f"**Category:** {category}\n\n"
                f"⚠️ **This will replace all current price tiers with category preset prices!**\n\n"
                f"❗ **Current custom prices will be lost!**\n\n"
                f"Are you sure you want to reset to preset prices?",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔄 Yes, Reset Prices", callback_data=f"confirm_reset_prices_{category}_{product_index}")],
                    [InlineKeyboardButton("🔙 Cancel", callback_data=f"edit_prices_{category}_{product_index}")]
                ]),
                parse_mode="Markdown"
            )
    
    elif data.startswith("prodinputprice_type_"):
        # Handle "Type New Price" button for existing product price editing
        await query.answer()
        
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await query.answer("❌ Access denied - Admin only", show_alert=True)
            return
        
        # Check if user has an active edit session
        if user_id not in product_edit_state:
            await query.answer("❌ Edit session expired. Please start editing again.", show_alert=True)
            return
        
        edit_session = product_edit_state[user_id]
        
        # Verify this is a price tier edit session
        if edit_session.get('field') != 'price_tier_edit':
            await query.answer("❌ Invalid edit session", show_alert=True)
            return
        
        # Enable price input mode
        edit_session['awaiting_price_input'] = True
        
        tier_index = edit_session.get('tier_index', 0)
        current_tier_string = edit_session.get('current_tier_string', 'Unknown')
        
        # Safe Markdown escaping
        safe_tier = current_tier_string.replace('`', '\\`').replace('*', '\\*').replace('_', '\\_')
        
        await query.edit_message_text(
            f"💬 **Type New Price**\n\n"
            f"**Price Tier:** `{safe_tier}`\n\n"
            f"Simply type the new price you want to set.\n\n"
            f"**Examples:**\n"
            f"• $40\n"
            f"• 40\n"
            f"• 35.50\n\n"
            f"💡 Price must be between $1 and $500.\n\n"
            f"_Waiting for your input..._",
            parse_mode="Markdown"
        )
        
    elif data.startswith("confirm_delete_tier_") or data.startswith("confirm_reset_prices_"):
        # Handle price editing confirmations
        await query.answer()
        
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await query.answer("❌ Access denied - Admin only", show_alert=True)
            return
        
        if data.startswith("confirm_delete_tier_"):
            # Confirm delete price tier
            parts = data.replace("confirm_delete_tier_", "").rsplit("_", 1)
            if len(parts) != 2:
                await query.answer("❌ Invalid request", show_alert=True)
                return
            
            category_and_index = parts[0].rsplit("_", 1)
            if len(category_and_index) != 2:
                await query.answer("❌ Invalid selection", show_alert=True)
                return
            
            category = category_and_index[0]
            try:
                product_index = int(category_and_index[1])
                tier_index = int(parts[1])
            except ValueError:
                await query.answer("❌ Invalid indices", show_alert=True)
                return
            
            if category not in fallback_products or product_index >= len(fallback_products[category]):
                await query.answer("❌ Product not found", show_alert=True)
                return
            
            product = fallback_products[category][product_index]
            current_prices = product.get('prices', [])
            
            if tier_index >= len(current_prices):
                await query.answer("❌ Price tier not found", show_alert=True)
                return
            
            deleted_tier = current_prices[tier_index]
            
            # Delete the price tier
            current_prices.pop(tier_index)
            fallback_products[category][product_index]['prices'] = current_prices
            save_bot_data()  # Save changes immediately
            
            await query.answer(f"✅ Price tier deleted: {deleted_tier[:30]}...", show_alert=True)
            
            # Return to price editing interface
            new_query = query
            new_query.data = f"edit_prices_{category}_{product_index}"
            return await handle_menu_callback(update, context)
        
        elif data.startswith("confirm_reset_prices_"):
            # Confirm reset to preset prices
            parts = data.replace("confirm_reset_prices_", "").rsplit("_", 1)
            if len(parts) != 2:
                await query.answer("❌ Invalid request", show_alert=True)
                return
            
            category = parts[0]
            try:
                product_index = int(parts[1])
            except ValueError:
                await query.answer("❌ Invalid product index", show_alert=True)
                return
            
            if category not in fallback_products or product_index >= len(fallback_products[category]):
                await query.answer("❌ Product not found", show_alert=True)
                return
            
            product = fallback_products[category][product_index]
            
            # Generate preset prices based on category and star rating
            star_count = product.get('grade', '⭐⭐⭐').count('⭐')
            if star_count < 2:
                star_count = 3  # Default to 3-star
            elif star_count > 5:
                star_count = 5  # Max 5-star
            
            category_key = {
                '🌿 Flower': 'flower',
                '🖊️ Carts': 'carts',
                '🍄 Shrooms': 'shrooms',
                '💊 Pills': 'pills',
                '🧪 Syrup': 'syrup'
            }.get(category, 'flower')
            
            # Reset to preset prices from database
            pricing_templates = get_pricing_templates()
            preset_prices = []
            if category_key == 'flower':
                preset_data = pricing_templates['flower'].get(star_count, pricing_templates['flower'].get(5, {}))
                preset_prices = [
                    f"8th 🎱 ${preset_data.get('🎱', 35)}",
                    f"Quarter 🪙 ${preset_data.get('🪙', 55)}",
                    f"Half 🥝 ${preset_data.get('🥝', 75)}",
                    f"Ounce 🧅 ${preset_data.get('🧅', 145)}",
                    f"2oz 🧅🧅 ${preset_data.get('🧅🧅', 225)}",
                    f"QP 🍔 ${preset_data.get('🍔', 400)}"
                ]
            elif category_key == 'carts':
                preset_data = pricing_templates['carts'].get(star_count, pricing_templates['carts'].get(5, {}))
                preset_prices = [
                    f"1pc ${preset_data.get('1pc', 50)}",
                    f"2pc ${preset_data.get('2pc', 95)}",
                    f"3pc ${preset_data.get('3pc', 130)}",
                    f"4pc ${preset_data.get('4pc', 165)}",
                    f"5pc ${preset_data.get('5pc', 190)}",
                    f"10pc ${preset_data.get('10pc', 295)}",
                    f"25pc ${preset_data.get('25pc', 650)}"
                ]
            elif category_key == 'pills':
                preset_key = str(star_count)
                preset_data = pricing_templates['pills'].get(preset_key, pricing_templates['pills'].get('3', {}))
                preset_prices = [
                    f"1 ${preset_data.get('1', 15)}",
                    f"2 ${preset_data.get('2', 25)}",
                    f"4 ${preset_data.get('4', 40)}",
                    f"5 ${preset_data.get('5', 45)}"
                ]
            else:
                # For other categories, create basic preset
                preset_prices = [
                    f"Standard $25",
                    f"Premium $45"
                ]
            
            # Apply preset prices
            fallback_products[category][product_index]['prices'] = preset_prices
            save_bot_data()  # Save changes immediately
            
            await query.answer(f"✅ Prices reset to {star_count}-star preset!", show_alert=True)
            
            # Return to price editing interface
            new_query = query
            new_query.data = f"edit_prices_{category}_{product_index}"
            return await handle_menu_callback(update, context)
    
    elif data == "price_info":
        # Handle price info button (informational only)
        await query.answer("💡 This shows current price tier information", show_alert=False)
        return
    
    elif data == "auto_alerts_on":
        # Enable auto-alerts
        await query.answer()
        user_id = query.from_user.id
        
        # Update user settings to enable auto-alerts
        current_settings = user_reup_settings.get(user_id, {'mute_days': 1})
        current_settings['auto_alerts'] = True
        user_reup_settings[user_id] = current_settings
        save_bot_data()  # Save changes
        
        # Refresh notification settings interface to show immediate feedback
        # (Using same pattern as manual_mute_ handlers)
        current_user_region = user_regions.get(user_id, "Not Set")
        current_settings = user_reup_settings.get(user_id, {'mute_days': 1, 'auto_alerts': True})
        auto_mute_days = current_settings.get('mute_days', 1)
        currently_muted = is_user_muted(user_id)
        
        if currently_muted:
            mute_until = user_notification_mutes.get(user_id)
            if mute_until:
                time_remaining = mute_until - datetime.now()
                if time_remaining.total_seconds() > 0:
                    days = time_remaining.days
                    hours = int(time_remaining.seconds / 3600)
                    if days > 0:
                        mute_status = f"Muted for {days} more day{'s' if days > 1 else ''}"
                    else:
                        mute_status = f"Muted for {hours} more hour{'s' if hours > 1 else ''}"
                else:
                    mute_status = "Not muted"
            else:
                mute_status = "Not muted"
        else:
            mute_status = "Not muted"
        
        buttons = []
        
        # Region section
        if current_user_region != "Not Set":
            buttons.append([InlineKeyboardButton(f"📍 Change Region (Currently: {current_user_region})", callback_data="show_regions")])
        else:
            buttons.append([InlineKeyboardButton("📍 Select Your Region", callback_data="show_regions")])
        
        # Section 1: Manual Mute Control
        buttons.append([InlineKeyboardButton("━━ 🔕 Manual Mute Control ━━", callback_data="manual_header")])
        
        if currently_muted:
            buttons.append([InlineKeyboardButton("🔔 Remove Mute Now", callback_data="manual_mute_0")])
        else:
            manual_row1 = []
            manual_row2 = []
            for days in [1, 2, 3, 4]:
                manual_row1.append(InlineKeyboardButton(f"{days}d", callback_data=f"manual_mute_{days}"))
            for days in [5, 6, 7, 8]:
                manual_row2.append(InlineKeyboardButton(f"{days}d", callback_data=f"manual_mute_{days}"))
            buttons.append(manual_row1)
            buttons.append(manual_row2)
        
        # Section 2: Auto-Mute Settings
        buttons.append([InlineKeyboardButton("━━ ⚙️ Auto-Mute After Orders ━━", callback_data="auto_header")])
        
        auto_row1 = []
        auto_row2 = []
        auto_row3 = []
        
        for days in [1, 2, 3, 4]:
            button_text = f"{'✅ ' if days == auto_mute_days else ''}{days}d"
            auto_row1.append(InlineKeyboardButton(button_text, callback_data=f"auto_mute_{days}"))
        
        for days in [5, 6, 7, 8]:
            button_text = f"{'✅ ' if days == auto_mute_days else ''}{days}d"
            auto_row2.append(InlineKeyboardButton(button_text, callback_data=f"auto_mute_{days}"))
        
        for days in [9, 10, 11, 12]:
            button_text = f"{'✅ ' if days == auto_mute_days else ''}{days}d"
            auto_row3.append(InlineKeyboardButton(button_text, callback_data=f"auto_mute_{days}"))
        
        buttons.append(auto_row1)
        buttons.append(auto_row2)
        buttons.append(auto_row3)
        
        # Section 3: Auto-Alerts Toggle
        buttons.append([InlineKeyboardButton("━━ 📱 Auto-Alerts Control ━━", callback_data="alerts_header")])
        
        # Get current auto-alerts setting (now ON)
        auto_alerts_enabled = True
        
        alerts_row = []
        alerts_row.append(InlineKeyboardButton(f"{'✅ ' if auto_alerts_enabled else ''}ON", callback_data="auto_alerts_on"))
        alerts_row.append(InlineKeyboardButton(f"{'✅ ' if not auto_alerts_enabled else ''}OFF", callback_data="auto_alerts_off"))
        buttons.append(alerts_row)
        
        buttons.append([InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")])
        
        # Format display text
        if auto_mute_days == 0:
            auto_mute_text = "1 day (default)"
            user_reup_settings[user_id] = {'mute_days': 1, 'auto_alerts': auto_alerts_enabled}
            save_bot_data()
        else:
            auto_mute_text = f"{auto_mute_days} day{'s' if auto_mute_days != 1 else ''} after purchases"
        
        auto_alerts_text = "ON" if auto_alerts_enabled else "OFF"
        
        await safe_edit_or_replace_message(
            query,
            f"📍 **Notification Settings**\n\n"
            f"🎯 **Region:** {current_user_region}\n"
            f"🔕 **Manual Status:** {mute_status}\n"
            f"⚙️ **Auto-mute Setting:** {auto_mute_text}\n"
            f"📱 **Auto-Alerts:** {auto_alerts_text}\n\n"
            f"📄 **How it works:**\n"
            f"• **Manual Mute:** Immediately mute notifications for a set duration\n"
            f"• **Auto-Mute:** Automatically mute after placing orders (default: 24 hours)\n"
            f"• **Auto-Alerts:** Location notifications when driver enters your region\n"
            f"• Main alerts (shop open, fire sale) always get through",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
        
        print(f"📱 User {user_id} enabled auto-alerts")
    
    elif data == "auto_alerts_off":
        # Disable auto-alerts
        await query.answer()
        user_id = query.from_user.id
        
        # Update user settings to disable auto-alerts
        current_settings = user_reup_settings.get(user_id, {'mute_days': 1})
        current_settings['auto_alerts'] = False
        user_reup_settings[user_id] = current_settings
        save_bot_data()  # Save changes
        
        # Refresh notification settings interface to show immediate feedback
        # (Using same pattern as manual_mute_ handlers)
        current_user_region = user_regions.get(user_id, "Not Set")
        current_settings = user_reup_settings.get(user_id, {'mute_days': 1, 'auto_alerts': False})
        auto_mute_days = current_settings.get('mute_days', 1)
        currently_muted = is_user_muted(user_id)
        
        if currently_muted:
            mute_until = user_notification_mutes.get(user_id)
            if mute_until:
                time_remaining = mute_until - datetime.now()
                if time_remaining.total_seconds() > 0:
                    days = time_remaining.days
                    hours = int(time_remaining.seconds / 3600)
                    if days > 0:
                        mute_status = f"Muted for {days} more day{'s' if days > 1 else ''}"
                    else:
                        mute_status = f"Muted for {hours} more hour{'s' if hours > 1 else ''}"
                else:
                    mute_status = "Not muted"
            else:
                mute_status = "Not muted"
        else:
            mute_status = "Not muted"
        
        buttons = []
        
        # Region section
        if current_user_region != "Not Set":
            buttons.append([InlineKeyboardButton(f"📍 Change Region (Currently: {current_user_region})", callback_data="show_regions")])
        else:
            buttons.append([InlineKeyboardButton("📍 Select Your Region", callback_data="show_regions")])
        
        # Section 1: Manual Mute Control
        buttons.append([InlineKeyboardButton("━━ 🔕 Manual Mute Control ━━", callback_data="manual_header")])
        
        if currently_muted:
            buttons.append([InlineKeyboardButton("🔔 Remove Mute Now", callback_data="manual_mute_0")])
        else:
            manual_row1 = []
            manual_row2 = []
            for days in [1, 2, 3, 4]:
                manual_row1.append(InlineKeyboardButton(f"{days}d", callback_data=f"manual_mute_{days}"))
            for days in [5, 6, 7, 8]:
                manual_row2.append(InlineKeyboardButton(f"{days}d", callback_data=f"manual_mute_{days}"))
            buttons.append(manual_row1)
            buttons.append(manual_row2)
        
        # Section 2: Auto-Mute Settings
        buttons.append([InlineKeyboardButton("━━ ⚙️ Auto-Mute After Orders ━━", callback_data="auto_header")])
        
        auto_row1 = []
        auto_row2 = []
        auto_row3 = []
        
        for days in [1, 2, 3, 4]:
            button_text = f"{'✅ ' if days == auto_mute_days else ''}{days}d"
            auto_row1.append(InlineKeyboardButton(button_text, callback_data=f"auto_mute_{days}"))
        
        for days in [5, 6, 7, 8]:
            button_text = f"{'✅ ' if days == auto_mute_days else ''}{days}d"
            auto_row2.append(InlineKeyboardButton(button_text, callback_data=f"auto_mute_{days}"))
        
        for days in [9, 10, 11, 12]:
            button_text = f"{'✅ ' if days == auto_mute_days else ''}{days}d"
            auto_row3.append(InlineKeyboardButton(button_text, callback_data=f"auto_mute_{days}"))
        
        buttons.append(auto_row1)
        buttons.append(auto_row2)
        buttons.append(auto_row3)
        
        # Section 3: Auto-Alerts Toggle
        buttons.append([InlineKeyboardButton("━━ 📱 Auto-Alerts Control ━━", callback_data="alerts_header")])
        
        # Get current auto-alerts setting (now OFF)
        auto_alerts_enabled = False
        
        alerts_row = []
        alerts_row.append(InlineKeyboardButton(f"{'✅ ' if auto_alerts_enabled else ''}ON", callback_data="auto_alerts_on"))
        alerts_row.append(InlineKeyboardButton(f"{'✅ ' if not auto_alerts_enabled else ''}OFF", callback_data="auto_alerts_off"))
        buttons.append(alerts_row)
        
        buttons.append([InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")])
        
        # Format display text
        if auto_mute_days == 0:
            auto_mute_text = "1 day (default)"
            user_reup_settings[user_id] = {'mute_days': 1, 'auto_alerts': auto_alerts_enabled}
            save_bot_data()
        else:
            auto_mute_text = f"{auto_mute_days} day{'s' if auto_mute_days != 1 else ''} after purchases"
        
        auto_alerts_text = "ON" if auto_alerts_enabled else "OFF"
        
        await safe_edit_or_replace_message(
            query,
            f"📍 **Notification Settings**\n\n"
            f"🎯 **Region:** {current_user_region}\n"
            f"🔕 **Manual Status:** {mute_status}\n"
            f"⚙️ **Auto-mute Setting:** {auto_mute_text}\n"
            f"📱 **Auto-Alerts:** {auto_alerts_text}\n\n"
            f"📄 **How it works:**\n"
            f"• **Manual Mute:** Immediately mute notifications for a set duration\n"
            f"• **Auto-Mute:** Automatically mute after placing orders (default: 24 hours)\n"
            f"• **Auto-Alerts:** Location notifications when driver enters your region\n"
            f"• Main alerts (shop open, fire sale) always get through",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
        
        print(f"📱 User {user_id} disabled auto-alerts")
    
    elif data == "change_region":
        # Show clean notification settings interface (Option 3: Toggle Everything)
        await query.answer()
        current_user_region = user_regions.get(user_id, "Not Set")
        current_settings = user_reup_settings.get(user_id, {'mute_days': 1, 'auto_alerts': True})
        mute_days = current_settings.get('mute_days', 1)
        auto_alerts_enabled = current_settings.get('auto_alerts', True)
        
        # Check if user is currently muted
        currently_muted = is_user_muted(user_id)
        mute_status = "Not muted"
        if currently_muted and user_id in user_notification_mutes:
            mute_until = user_notification_mutes[user_id]
            time_left = mute_until - datetime.now()
            hours_left = int(time_left.total_seconds() / 3600)
            if hours_left > 24:
                days_left = int(hours_left / 24)
                mute_status = f"Muted ({days_left}d left)"
            else:
                mute_status = f"Muted ({hours_left}h left)"
        
        # Create clean toggle interface
        buttons = []
        
        # Region section with change button
        if current_user_region != "Not Set":
            buttons.append([InlineKeyboardButton(f"📍 Region: {current_user_region} [Change]", callback_data="show_regions")])
        else:
            buttons.append([InlineKeyboardButton("📍 Select Your Region", callback_data="show_regions")])
        
        # Manual Mute Section
        if currently_muted:
            # Show Unmute button
            buttons.append([
                InlineKeyboardButton("🔕 Manual Mute", callback_data="info_manual_mute"),
                InlineKeyboardButton("[Remove Mute]", callback_data="manual_mute_0")
            ])
        else:
            # Show Set Duration button (opens sub-menu)
            buttons.append([
                InlineKeyboardButton("🔕 Manual Mute", callback_data="info_manual_mute"),
                InlineKeyboardButton("[Set Duration ▼]", callback_data="manual_mute_menu")
            ])
        
        # Auto-Mute After Orders Section
        auto_mute_toggle_row = [InlineKeyboardButton("⚙️ Auto-Mute After Orders", callback_data="info_auto_mute")]
        # For now, always ON with duration selector - can add OFF option later if needed
        auto_mute_toggle_row.append(InlineKeyboardButton(f"[{mute_days}d ▼]", callback_data="auto_mute_menu"))
        buttons.append(auto_mute_toggle_row)
        
        # Auto-Alerts Toggle Section  
        alerts_toggle_row = [InlineKeyboardButton("📲 Auto-Alerts", callback_data="info_auto_alerts")]
        alerts_toggle_row.append(InlineKeyboardButton(f"[✅ ON]" if auto_alerts_enabled else "[OFF]", callback_data="auto_alerts_toggle"))
        buttons.append(alerts_toggle_row)
        
        # Shop Open Alerts Toggle
        shop_open_enabled = current_settings.get('shop_open_alerts', True)
        shop_open_row = [InlineKeyboardButton("🌞 Shop Open", callback_data="info_shop_open")]
        shop_open_row.append(InlineKeyboardButton(f"[✅ ON]" if shop_open_enabled else "[OFF]", callback_data="shop_open_toggle"))
        buttons.append(shop_open_row)
        
        # Shop Close Alerts Toggle
        shop_close_enabled = current_settings.get('shop_close_alerts', True)
        shop_close_row = [InlineKeyboardButton("🌚 Shop Close", callback_data="info_shop_close")]
        shop_close_row.append(InlineKeyboardButton(f"[✅ ON]" if shop_close_enabled else "[OFF]", callback_data="shop_close_toggle"))
        buttons.append(shop_close_row)
        
        # Fire Sale Alerts Toggle
        fire_sale_enabled = current_settings.get('fire_sale_alerts', True)
        fire_sale_row = [InlineKeyboardButton("🔥 Fire Sale Alerts", callback_data="info_fire_sale")]
        fire_sale_row.append(InlineKeyboardButton(f"[✅ ON]" if fire_sale_enabled else "[OFF]", callback_data="fire_sale_toggle"))
        buttons.append(fire_sale_row)
        
        # Info button at bottom
        buttons.append([InlineKeyboardButton("ℹ️ What do these do?", callback_data="notif_info_expand")])
        
        # Back button
        buttons.append([InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")])
        
        # Format auto-mute display text (default to 1 day for all users)
        if mute_days == 0:
            user_reup_settings[user_id] = {'mute_days': 1, 'auto_alerts': auto_alerts_enabled}
            mute_days = 1
            save_bot_data()
            print(f"🔄 Migrated user {user_id} from 0-day to 1-day auto-mute default")
        
        # Build clean status display
        settings_text = (
            f"📍 **Notification Settings**\n\n"
            f"**Current Status:**\n"
            f"• Region: {current_user_region}\n"
            f"• Muted: {mute_status}\n"
            f"• Auto-mute: {mute_days} day{'s' if mute_days != 1 else ''}\n"
            f"• Auto-alerts: {'ON' if auto_alerts_enabled else 'OFF'}\n"
            f"• Shop open: {'ON' if current_settings.get('shop_open_alerts', True) else 'OFF'}\n"
            f"• Shop close: {'ON' if current_settings.get('shop_close_alerts', True) else 'OFF'}\n"
            f"• Fire sales: {'ON' if current_settings.get('fire_sale_alerts', True) else 'OFF'}"
        )
        
        await safe_edit_or_replace_message(
            query,
            settings_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    elif data == "auto_alerts_toggle":
        # Toggle auto-alerts ON/OFF
        await query.answer()
        current_settings = user_reup_settings.get(user_id, {'auto_alerts': True})
        current_state = current_settings.get('auto_alerts', True)
        mute_days = current_settings.get('mute_days', 1)
        
        # Toggle the state
        new_state = not current_state
        
        # Update settings
        if user_id not in user_reup_settings:
            user_reup_settings[user_id] = {}
        user_reup_settings[user_id]['auto_alerts'] = new_state
        user_reup_settings[user_id]['mute_days'] = mute_days  # Preserve mute_days
        save_bot_data()
        
        print(f"📲 User {user_id} toggled auto-alerts to {'ON' if new_state else 'OFF'}")
        
        # Redirect back to main settings screen by simulating change_region callback
        # Create a mock query object with updated data
        from types import SimpleNamespace
        mock_query = SimpleNamespace(
            answer=query.answer,
            edit_message_text=query.edit_message_text,
            from_user=query.from_user,
            message=query.message
        )
        # Manually rebuild the settings screen
        current_user_region = user_regions.get(user_id, "Not Set")
        currently_muted = is_user_muted(user_id)
        mute_status = "Not muted"
        if currently_muted and user_id in user_notification_mutes:
            mute_until = user_notification_mutes[user_id]
            time_left = mute_until - datetime.now()
            hours_left = int(time_left.total_seconds() / 3600)
            if hours_left > 24:
                days_left = int(hours_left / 24)
                mute_status = f"Muted ({days_left}d left)"
            else:
                mute_status = f"Muted ({hours_left}h left)"
        
        # Build buttons
        buttons = []
        if current_user_region != "Not Set":
            buttons.append([InlineKeyboardButton(f"📍 Region: {current_user_region} [Change]", callback_data="show_regions")])
        else:
            buttons.append([InlineKeyboardButton("📍 Select Your Region", callback_data="show_regions")])
        
        if currently_muted:
            buttons.append([
                InlineKeyboardButton("🔕 Manual Mute", callback_data="info_manual_mute"),
                InlineKeyboardButton("[Remove Mute]", callback_data="manual_mute_0")
            ])
        else:
            buttons.append([
                InlineKeyboardButton("🔕 Manual Mute", callback_data="info_manual_mute"),
                InlineKeyboardButton("[Set Duration ▼]", callback_data="manual_mute_menu")
            ])
        
        auto_mute_toggle_row = [InlineKeyboardButton("⚙️ Auto-Mute After Orders", callback_data="info_auto_mute")]
        auto_mute_toggle_row.append(InlineKeyboardButton(f"[{mute_days}d ▼]", callback_data="auto_mute_menu"))
        buttons.append(auto_mute_toggle_row)
        
        alerts_toggle_row = [InlineKeyboardButton("📲 Auto-Alerts", callback_data="info_auto_alerts")]
        alerts_toggle_row.append(InlineKeyboardButton(f"[✅ ON]" if new_state else "[OFF]", callback_data="auto_alerts_toggle"))
        buttons.append(alerts_toggle_row)
        
        buttons.append([InlineKeyboardButton("ℹ️ What do these do?", callback_data="notif_info_expand")])
        buttons.append([InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")])
        
        settings_text = (
            f"📍 **Notification Settings**\n\n"
            f"**Current Status:**\n"
            f"• Region: {current_user_region}\n"
            f"• Muted: {mute_status}\n"
            f"• Auto-mute: {mute_days} day{'s' if mute_days != 1 else ''}\n"
            f"• Auto-alerts: {'ON' if new_state else 'OFF'}"
        )
        
        await safe_edit_or_replace_message(
            query,
            settings_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    elif data == "shop_open_toggle":
        # Toggle shop open alerts ON/OFF
        current_settings = user_reup_settings.get(user_id, {})
        current_state = current_settings.get('shop_open_alerts', True)
        new_state = not current_state
        
        # Update settings
        if user_id not in user_reup_settings:
            user_reup_settings[user_id] = {'mute_days': 1, 'auto_alerts': True}
        user_reup_settings[user_id]['shop_open_alerts'] = new_state
        save_bot_data()
        
        await query.answer(f"🌞 Shop open alerts: {'ON' if new_state else 'OFF'}", show_alert=False)
        print(f"🌞 User {user_id} toggled shop open alerts to {'ON' if new_state else 'OFF'}")
        
        # Manually set data to trigger change_region handler
        update.callback_query.data = "change_region"
        return await handle_callback_query(update, context)
    
    elif data == "shop_close_toggle":
        # Toggle shop close alerts ON/OFF
        current_settings = user_reup_settings.get(user_id, {})
        current_state = current_settings.get('shop_close_alerts', True)
        new_state = not current_state
        
        # Update settings
        if user_id not in user_reup_settings:
            user_reup_settings[user_id] = {'mute_days': 1, 'auto_alerts': True}
        user_reup_settings[user_id]['shop_close_alerts'] = new_state
        save_bot_data()
        
        await query.answer(f"🌚 Shop close alerts: {'ON' if new_state else 'OFF'}", show_alert=False)
        print(f"🌚 User {user_id} toggled shop close alerts to {'ON' if new_state else 'OFF'}")
        
        # Manually set data to trigger change_region handler
        update.callback_query.data = "change_region"
        return await handle_callback_query(update, context)
    
    elif data == "fire_sale_toggle":
        # Toggle fire sale alerts ON/OFF
        current_settings = user_reup_settings.get(user_id, {})
        current_state = current_settings.get('fire_sale_alerts', True)
        new_state = not current_state
        
        # Update settings
        if user_id not in user_reup_settings:
            user_reup_settings[user_id] = {'mute_days': 1, 'auto_alerts': True}
        user_reup_settings[user_id]['fire_sale_alerts'] = new_state
        save_bot_data()
        
        await query.answer(f"🔥 Fire sale alerts: {'ON' if new_state else 'OFF'}", show_alert=False)
        print(f"🔥 User {user_id} toggled fire sale alerts to {'ON' if new_state else 'OFF'}")
        
        # Manually set data to trigger change_region handler
        update.callback_query.data = "change_region"
        return await handle_callback_query(update, context)
    
    elif data == "notif_info_expand":
        # Show expandable info section
        await query.answer()
        
        info_text = (
            "ℹ️ **What do these do?**\n\n"
            "🔕 **Manual Mute:**\n"
            "Immediately mute notifications for a set duration. Perfect for when you're stocked up.\n\n"
            "⚙️ **Auto-Mute After Orders:**\n"
            "Automatically mute after placing orders (default: 24 hours). Prevents notification spam when you don't need a reup.\n\n"
            "📲 **Auto-Alerts:**\n"
            "Get notified when driver enters your region. Turn OFF if you only want main alerts.\n\n"
            "🌞 **Shop Open:**\n"
            "Get notified when shop opens for business.\n\n"
            "🌚 **Shop Close:**\n"
            "Get notified before shop closes.\n\n"
            "🔥 **Fire Sale Alerts:**\n"
            "Get notified about special fire sale deals (only sent when you're not on cooldown)."
        )
        
        buttons = [[InlineKeyboardButton("🔙 Back to Settings", callback_data="change_region")]]
        
        await safe_edit_or_replace_message(
            query,
            info_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    elif data in ["divider", "info_manual_mute", "info_auto_mute", "info_auto_alerts", "info_shop_open", "info_shop_close", "info_fire_sale", "manual_header", "auto_header", "alerts_header"]:
        # No-op for dividers and info labels (just visual elements)
        await query.answer()
    
    elif data == "saved_addresses":
        await query.answer()
        # Show saved addresses management interface
        # Load user addresses on-demand
        user_address_list = get_user_addresses(user_id, user_addresses)
        
        
        buttons = []
        
        if user_address_list:
            for i, addr in enumerate(user_address_list):
                clean_addr = strip_coordinates_from_address(addr['address'])
                buttons.append([InlineKeyboardButton(f"📍 {addr['name']}: {clean_addr[:30]}{'...' if len(clean_addr) > 30 else ''}", callback_data=f"view_address_{i}")])
        
        # Add new address button (only if less than 2 addresses)
        if len(user_address_list) < 2:
            buttons.append([InlineKeyboardButton("➕ Add Address", callback_data="add_address")])
        else:
            buttons.append([InlineKeyboardButton("⚠️ Max 2 addresses", callback_data="max_addresses")])
        
        buttons.append([InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")])
        
        address_text = f"🏠 **Saved Addresses** ({len(user_address_list)}/2)\n\n"
        
        if user_address_list:
            address_text += "📋 **Your saved addresses:**\n"
            for i, addr in enumerate(user_address_list):
                clean_addr = strip_coordinates_from_address(addr['address'])
                address_text += f"**{i+1}.** {addr['name']}\n📍 {clean_addr}\n\n"
            address_text += "💡 *Click an address to edit or delete it*\n\n"
        else:
            address_text += "📍 You haven't saved any addresses yet.\n\n"
        
        address_text += "**Why save addresses?**\n• Faster checkout\n• Precise delivery locations"
        
        await safe_edit_or_replace_message(
            query,
            address_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    elif data == "view_orders":
        await query.answer()
        # Show user's order history
        user_order_list = user_orders.get(user_id, [])
        
        buttons = []
        buttons.append([InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")])
        
        if user_order_list:
            order_text = f"📋 **Your Order History**\n\n"
            order_text += f"📊 **Total Orders:** {len(user_order_list)}\n"
            order_text += f"🛒 **Completed Purchases:** {user_purchase_count.get(user_id, 0)}\n\n"
            
            # Show recent orders (last 5)
            recent_orders = user_order_list[-5:]
            for i, order in enumerate(reversed(recent_orders)):
                order_text += f"**Order #{len(user_order_list) - i}**\n"
                order_text += f"📅 {order.get('timestamp', 'Unknown date')}\n"
                
                # Show items in order
                if 'items' in order:
                    order_text += f"🛍️ Items: {', '.join(order['items'])}\n"
                
                if 'total' in order:
                    order_text += f"💰 Total: ${order['total']}\n"
                
                if 'status' in order:
                    status_emoji = "✅" if order['status'] == "completed" else "⏳"
                    order_text += f"{status_emoji} Status: {order['status'].title()}\n"
                
                order_text += "\n"
        else:
            order_text = "📋 **Your Order History**\n\n"
            order_text += "📦 You haven't placed any orders yet.\n\n"
            order_text += "🛍️ **Ready to start shopping?**\n"
            order_text += "Browse our products and place your first order!"
        
        await safe_edit_or_replace_message(
            query,
            order_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    elif data.startswith("view_address_"):
        await query.answer()
        # View/Edit/Delete specific address
        address_index = int(data.replace("view_address_", ""))
        # Load user addresses on-demand
        user_address_list = get_user_addresses(user_id, user_addresses)
        
        if address_index < len(user_address_list):
            addr = user_address_list[address_index]
            
            buttons = [
                [InlineKeyboardButton("✏️ Edit Name", callback_data=f"edit_address_name_{address_index}")],
                [InlineKeyboardButton("📍 Edit", callback_data=f"edit_address_location_{address_index}")],
                [InlineKeyboardButton("🗑️ Delete", callback_data=f"delete_address_{address_index}")],
                [InlineKeyboardButton("🔙 Back to Addresses", callback_data="saved_addresses")]
            ]
            
            clean_addr = strip_coordinates_from_address(addr['address'])
            await query.edit_message_text(
                f"📍 **Address Details**\n\n"
                f"**Name:** {addr['name']}\n"
                f"**Address:** {clean_addr}\n\n"
                f"What would you like to do?",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="Markdown"
            )
    
    
    elif data.startswith("edit_address_name_"):
        # Edit address name
        address_index = int(data.replace("edit_address_name_", ""))
        # Load user addresses on-demand
        user_address_list = get_user_addresses(user_id, user_addresses)
        
        if address_index < len(user_address_list):
            address_input_state[user_id] = {
                'step': 'name',
                'editing_index': address_index,
                'temp_data': user_address_list[address_index].copy()
            }
            
            buttons = [[InlineKeyboardButton("❌ Cancel", callback_data=f"view_address_{address_index}")]]
            
            await query.edit_message_text(
                f"✏️ **Edit Address Name**\n\n"
                f"📝 **Current name:** {user_address_list[address_index]['name']}\n\n"
                f"💬 Enter the new name:",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="Markdown"
            )
    
    elif data.startswith("edit_address_location_"):
        # Edit address location
        address_index = int(data.replace("edit_address_location_", ""))
        # Load user addresses on-demand
        user_address_list = get_user_addresses(user_id, user_addresses)
        
        if address_index < len(user_address_list):
            address_input_state[user_id] = {
                'step': 'address',
                'editing_index': address_index,
                'temp_data': user_address_list[address_index].copy()
            }
            
            buttons = [[InlineKeyboardButton("❌ Cancel", callback_data=f"view_address_{address_index}")]]
            
            await query.edit_message_text(
                f"📍 **Edit Address Location**\n\n"
                f"📝 **Current address:** {user_address_list[address_index]['address']}\n\n"
                f"💬 Enter the new address:",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="Markdown"
            )
    
    elif data.startswith("delete_address_"):
        # Delete address confirmation
        address_index = int(data.replace("delete_address_", ""))
        # Load user addresses on-demand
        user_address_list = get_user_addresses(user_id, user_addresses)
        
        if address_index < len(user_address_list):
            addr = user_address_list[address_index]
            
            buttons = [
                [InlineKeyboardButton("✅ Yes, Delete", callback_data=f"confirm_delete_{address_index}")],
                [InlineKeyboardButton("❌ Cancel", callback_data=f"view_address_{address_index}")]
            ]
            
            clean_addr = strip_coordinates_from_address(addr['address'])
            await query.edit_message_text(
                f"🗑️ **Delete Address**\n\n"
                f"Are you sure you want to delete this address?\n\n"
                f"**{addr['name']}**\n📍 {clean_addr}\n\n"
                f"⚠️ This action cannot be undone.",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="Markdown"
            )
    
    elif data.startswith("confirm_delete_"):
        # Actually delete the address
        address_index = int(data.replace("confirm_delete_", ""))
        # Load user addresses on-demand
        user_address_list = get_user_addresses(user_id, user_addresses)
        
        if address_index < len(user_address_list):
            deleted_addr = user_address_list.pop(address_index)
            user_addresses[user_id] = user_address_list
            
            buttons = [[InlineKeyboardButton("🔙 Back to Addresses", callback_data="saved_addresses")]]
            
            await query.edit_message_text(
                f"✅ **Address Deleted**\n\n"
                f"📍 **{deleted_addr['name']}** has been removed from your saved addresses.",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="Markdown"
            )
    
    elif data == "max_addresses":
        # Just show info about max addresses
        await query.answer("You can only save up to 2 addresses. Delete one first to add a new one.", show_alert=True)
    
    elif data.startswith("order_address_"):
        await query.answer()
        # User selected a saved address for order
        address_index = int(data.replace("order_address_", ""))
        # Load user addresses on-demand
        user_address_list = get_user_addresses(user_id, user_addresses)
        
        if address_index < len(user_address_list):
            selected_address = user_address_list[address_index]
            
            # Show "Please wait" message while processing
            await query.edit_message_text(
                "⏳ **Processing your order...**\n\n"
                "Validating address and preparing your order.\n\n"
                "⚠️ **Please wait at least 10 seconds for order to confirm**",
                parse_mode="Markdown"
            )
            
            # Ensure address has coordinates for distance calculation
            address_with_coords = ensure_address_has_coordinates(selected_address['address'])
            if not address_with_coords:
                address_with_coords = selected_address['address']  # Fallback to original if geocoding fails
            
            # CRITICAL FIX: Update saved address with coordinates if they were added
            if address_with_coords != selected_address['address'] and '|' in address_with_coords:
                user_address_list[address_index]['address'] = address_with_coords
                user_addresses[user_id] = user_address_list
                save_bot_data()  # Persist the coordinate update
                print(f"✅ Updated saved address with coordinates: {selected_address['name']}")
            
            # Calculate and store checkout discounts to prevent "fake" discounts
            cart_breakdown = calculate_cart_total_with_discounts(user_id)
            
            # Store selected address (with coordinates) and checkout discounts for order
            order_address_state[user_id] = {
                'address_name': selected_address['name'],
                'address_text': address_with_coords,  # Use address with coordinates
                'checkout_discounts': cart_breakdown["discount_lines"],
                'checkout_subtotal': cart_breakdown["subtotal"],
                'checkout_total_discount': cart_breakdown["total_discount"],
                'checkout_final_total': cart_breakdown["final_total"]
            }
            
            # Now place the order with the selected address
            await place_order_with_address(query, context, user_id)
    
    elif data == "order_new_address":
        # User wants to enter a new address for this order
        address_input_state[user_id] = {
            'step': 'order_address',  # Special step for order address
            'editing_index': None,
            'temp_data': {}
        }
        
        buttons = [[InlineKeyboardButton("❌ Cancel", callback_data="place_order")]]
        
        await query.edit_message_text(
            f"📝 **Enter Delivery Address**\n\n"
            f"📍 Type your delivery address below\n\n"
            f"Please add directional letters (N/S/E/W) and city if outside Philadelphia.\n"
            f"Example: `123 Main St, Philadelphia, PA`\n\n"
            f"💬 Type your address:",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    elif data == "save_order_address":
        # Save the entered address and then place order
        print(f"🔵 DEBUG: save_order_address clicked by user {user_id}")
        if user_id in order_address_state:
            address_text = order_address_state[user_id]['address_text']
            print(f"🔵 DEBUG: Found address in state: {address_text}")
            
            # Calculate driving time for dynamic minimum check
            driving_time_info = await calculate_driving_time(address_text)
            dynamic_minimum = minimum_order_amount  # Default
            
            if driving_time_info and 'duration_mins' in driving_time_info:
                dynamic_minimum = get_minimum_for_drive_time(driving_time_info['duration_mins'])
                print(f"📏 Dynamic minimum calculated: ${dynamic_minimum:.2f} for {driving_time_info['duration_mins']} min drive")
            elif driving_time_info is None:
                # Driver location not available - use highest tier for safety
                dynamic_minimum = distance_tiers.get('46+', 100)
                print(f"⚠️ Using highest minimum (${dynamic_minimum}) - driver location unavailable")
            
            # Calculate and store checkout discounts to prevent "fake" discounts
            cart_breakdown = calculate_cart_total_with_discounts(user_id)
            subtotal = cart_breakdown["subtotal"]
            
            # Check if order meets dynamic minimum
            if subtotal < dynamic_minimum:
                delta_needed = dynamic_minimum - subtotal
                drive_info = f" ({int(driving_time_info['duration_mins'])} min drive)" if driving_time_info and 'duration_mins' in driving_time_info else ""
                
                # Soft block: Show warning but allow them to proceed anyway
                if allow_conditional_orders:
                    # Store the conditional order info in context for order creation
                    context.user_data['is_conditional'] = True
                    context.user_data['amount_short'] = delta_needed
                    context.user_data['expected_minimum'] = dynamic_minimum
                    context.user_data['save_address'] = True  # Flag to save address when forcing order
                    
                    await query.edit_message_text(
                        f"⚠️ **Order Below Minimum**\n\n"
                        f"**Your Total:** ${subtotal:.2f}\n"
                        f"**Minimum Order:** ${dynamic_minimum:.2f}{drive_info}\n"
                        f"**You're ${delta_needed:.2f} short**\n\n"
                        f"⚠️ Your order is below the minimum order amount, we might not be able to get to you unless another order in your area brings a driver closer to you. If you know shop is heading to your way soon ignore this message.\n\n"
                        f"You can still place this order, but fulfillment is not guaranteed.",
                        reply_markup=InlineKeyboardMarkup([
                            [InlineKeyboardButton("✅ Place Order Anyway", callback_data="save_order_force")],
                            [InlineKeyboardButton("🛍️ Add More Items", callback_data="browse_products")],
                            [InlineKeyboardButton("🔙 Back to Cart", callback_data="view_cart")]
                        ]),
                        parse_mode="Markdown"
                    )
                    return
                else:
                    # Hard block: Don't allow order at all
                    await query.edit_message_text(
                        f"❌ **Order Below Minimum**\n\n"
                        f"**Your Total:** ${subtotal:.2f}\n"
                        f"**Minimum Order:** ${dynamic_minimum:.2f}{drive_info}\n"
                        f"**Add ${delta_needed:.2f} more** to reach the minimum.\n\n"
                        f"💡 The minimum changes based on driving distance to ensure fair pricing!",
                        reply_markup=InlineKeyboardMarkup([
                            [InlineKeyboardButton("🛍️ Continue", callback_data="browse_products")],
                            [InlineKeyboardButton("🔙 Back to Cart", callback_data="view_cart")]
                        ]),
                        parse_mode="Markdown"
                    )
                    return
            
            # Order meets minimum or no minimum check needed
            context.user_data['is_conditional'] = False
            
            # Check if user can save another address - load on-demand
            user_address_list = get_user_addresses(user_id, user_addresses)
            if len(user_address_list) < 2:
                # Add to saved addresses
                if user_id not in user_addresses:
                    user_addresses[user_id] = []
                
                new_address = {
                    'name': f"Address {len(user_address_list) + 1}",
                    'address': address_text
                }
                user_addresses[user_id].append(new_address)
                print(f"🔵 DEBUG: Saved address: {new_address}")
                
                # CRITICAL FIX: Save immediately to persist the address 
                save_bot_data()  # Save after address changes
                
                # Update the order address state with the proper name and checkout discounts
                order_address_state[user_id].update({
                    'address_name': new_address['name'],
                    'checkout_discounts': cart_breakdown["discount_lines"],
                    'checkout_subtotal': cart_breakdown["subtotal"],
                    'checkout_total_discount': cart_breakdown["total_discount"],
                    'checkout_final_total': cart_breakdown["final_total"]
                })
            
            # Now place the order
            print(f"🔵 DEBUG: Calling place_order_with_address for save_order_address")
            await place_order_with_address(query, context, user_id)
        else:
            print(f"🔴 DEBUG: No address state found for user {user_id}")
            await query.edit_message_text("❌ No delivery address found. Please try again.")
    
    elif data == "confirm_order_address":
        # Just place the order without saving address
        print(f"🟢 DEBUG: confirm_order_address clicked by user {user_id}")
        if user_id in order_address_state:
            address_text = order_address_state[user_id]['address_text']
            print(f"🟢 DEBUG: Found address in state: {address_text}")
            
            # Calculate driving time for dynamic minimum check
            driving_time_info = await calculate_driving_time(address_text)
            dynamic_minimum = minimum_order_amount  # Default
            
            if driving_time_info and 'duration_mins' in driving_time_info:
                dynamic_minimum = get_minimum_for_drive_time(driving_time_info['duration_mins'])
                print(f"📏 Dynamic minimum calculated: ${dynamic_minimum:.2f} for {driving_time_info['duration_mins']} min drive")
            elif driving_time_info is None:
                # Driver location not available - use highest tier for safety
                dynamic_minimum = distance_tiers.get('46+', 100)
                print(f"⚠️ Using highest minimum (${dynamic_minimum}) - driver location unavailable")
            
            # Calculate and store checkout discounts to prevent "fake" discounts
            cart_breakdown = calculate_cart_total_with_discounts(user_id)
            subtotal = cart_breakdown["subtotal"]
            
            # Check if order meets dynamic minimum
            if subtotal < dynamic_minimum:
                delta_needed = dynamic_minimum - subtotal
                drive_info = f" ({int(driving_time_info['duration_mins'])} min drive)" if driving_time_info and 'duration_mins' in driving_time_info else ""
                
                # Soft block: Show warning but allow them to proceed anyway
                if allow_conditional_orders:
                    # Store the conditional order info in context for order creation
                    context.user_data['is_conditional'] = True
                    context.user_data['amount_short'] = delta_needed
                    context.user_data['expected_minimum'] = dynamic_minimum
                    
                    await query.edit_message_text(
                        f"⚠️ **Order Below Minimum**\n\n"
                        f"**Your Total:** ${subtotal:.2f}\n"
                        f"**Minimum Order:** ${dynamic_minimum:.2f}{drive_info}\n"
                        f"**You're ${delta_needed:.2f} short**\n\n"
                        f"⚠️ Your order is below the minimum order amount, we might not be able to get to you unless another order in your area brings a driver closer to you. If you know shop is heading to your way soon ignore this message.\n\n"
                        f"You can still place this order, but fulfillment is not guaranteed.",
                        reply_markup=InlineKeyboardMarkup([
                            [InlineKeyboardButton("✅ Place Order Anyway", callback_data="confirm_order_force")],
                            [InlineKeyboardButton("🛍️ Add More Items", callback_data="browse_products")],
                            [InlineKeyboardButton("🔙 Back to Cart", callback_data="view_cart")]
                        ]),
                        parse_mode="Markdown"
                    )
                    return
                else:
                    # Hard block: Don't allow order at all
                    await query.edit_message_text(
                        f"❌ **Order Below Minimum**\n\n"
                        f"**Your Total:** ${subtotal:.2f}\n"
                        f"**Minimum Order:** ${dynamic_minimum:.2f}{drive_info}\n"
                        f"**Add ${delta_needed:.2f} more** to reach the minimum.\n\n"
                        f"💡 The minimum changes based on driving distance to ensure fair pricing!",
                        reply_markup=InlineKeyboardMarkup([
                            [InlineKeyboardButton("🛍️ Continue", callback_data="browse_products")],
                            [InlineKeyboardButton("🔙 Back to Cart", callback_data="view_cart")]
                        ]),
                        parse_mode="Markdown"
                    )
                    return
            
            # Order meets minimum or no minimum check needed
            context.user_data['is_conditional'] = False
            
            # Ensure address_name is set and add checkout discounts
            order_address_state[user_id].update({
                'address_name': order_address_state[user_id].get('address_name', 'Custom'),
                'checkout_discounts': cart_breakdown["discount_lines"],
                'checkout_subtotal': cart_breakdown["subtotal"],
                'checkout_total_discount': cart_breakdown["total_discount"],
                'checkout_final_total': cart_breakdown["final_total"]
            })
            
            print(f"🟢 DEBUG: Calling place_order_with_address for confirm_order_address")
            await place_order_with_address(query, context, user_id)
        else:
            print(f"🔴 DEBUG: No address state found for user {user_id}")
            await query.edit_message_text("❌ No delivery address found. Please try again.")
    
    elif data == "confirm_order_force":
        # User chose to place order anyway despite being below minimum
        print(f"🟠 DEBUG: confirm_order_force clicked by user {user_id}")
        if user_id in order_address_state:
            # is_conditional flag already set in context from previous step
            cart_breakdown = calculate_cart_total_with_discounts(user_id)
            
            # Ensure address_name is set and add checkout discounts
            order_address_state[user_id].update({
                'address_name': order_address_state[user_id].get('address_name', 'Custom'),
                'checkout_discounts': cart_breakdown["discount_lines"],
                'checkout_subtotal': cart_breakdown["subtotal"],
                'checkout_total_discount': cart_breakdown["total_discount"],
                'checkout_final_total': cart_breakdown["final_total"]
            })
            
            print(f"🟠 DEBUG: Placing conditional order for user {user_id}")
            await place_order_with_address(query, context, user_id)
        else:
            print(f"🔴 DEBUG: No address state found for user {user_id}")
            await query.edit_message_text("❌ No delivery address found. Please try again.")
    
    elif data == "save_order_force":
        # User chose to save address and place order anyway despite being below minimum
        print(f"🟠 DEBUG: save_order_force clicked by user {user_id}")
        if user_id in order_address_state:
            address_text = order_address_state[user_id]['address_text']
            # is_conditional flag already set in context from previous step
            
            cart_breakdown = calculate_cart_total_with_discounts(user_id)
            
            # Save address if requested
            if context.user_data.get('save_address'):
                # Load user addresses on-demand
                user_address_list = get_user_addresses(user_id, user_addresses)
                if len(user_address_list) < 2:
                    if user_id not in user_addresses:
                        user_addresses[user_id] = []
                    
                    new_address = {
                        'name': f"Address {len(user_address_list) + 1}",
                        'address': address_text
                    }
                    user_addresses[user_id].append(new_address)
                    print(f"🟠 DEBUG: Saved address for conditional order: {new_address}")
                    save_bot_data()
                    
                    order_address_state[user_id].update({
                        'address_name': new_address['name']
                    })
            
            # Update checkout discounts
            order_address_state[user_id].update({
                'checkout_discounts': cart_breakdown["discount_lines"],
                'checkout_subtotal': cart_breakdown["subtotal"],
                'checkout_total_discount': cart_breakdown["total_discount"],
                'checkout_final_total': cart_breakdown["final_total"]
            })
            
            print(f"🟠 DEBUG: Placing conditional order with saved address for user {user_id}")
            await place_order_with_address(query, context, user_id)
        else:
            print(f"🔴 DEBUG: No address state found for user {user_id}")
            await query.edit_message_text("❌ No delivery address found. Please try again.")
    
    elif data == "delivery_force_direct":
        # User chose to place delivery order anyway despite being below minimum (from direct text input flow)
        print(f"🟠 DEBUG: delivery_force_direct clicked by user {user_id}")
        if user_id in order_address_state:
            # is_conditional flag already set in context from previous step
            cart_breakdown = calculate_cart_total_with_discounts(user_id)
            
            # Update checkout discounts in order state
            order_address_state[user_id].update({
                'checkout_discounts': cart_breakdown["discount_lines"],
                'checkout_subtotal': cart_breakdown["subtotal"],
                'checkout_total_discount': cart_breakdown["total_discount"],
                'checkout_final_total': cart_breakdown["final_total"]
            })
            
            print(f"🟠 DEBUG: Placing conditional delivery order (direct flow) for user {user_id}")
            await place_order_with_address(query, context, user_id)
        else:
            print(f"🔴 DEBUG: No address state found for user {user_id}")
            await query.edit_message_text("❌ No delivery address found. Please try again.")
    
    elif data == "checkout_save_address_yes":
        # User chose to save address and place order (from checkout flow)
        await query.answer()
        print(f"💾 DEBUG: checkout_save_address_yes clicked by user {user_id}")
        
        if user_id in order_address_state:
            address_text = order_address_state[user_id]['address_text']
            
            # Save address if user has < 2 addresses - load on-demand
            user_address_list = get_user_addresses(user_id, user_addresses)
            if len(user_address_list) < 2:
                if user_id not in user_addresses:
                    user_addresses[user_id] = []
                
                new_address = {
                    'name': f"Address {len(user_address_list) + 1}",
                    'address': address_text  # Already has coordinates embedded
                }
                user_addresses[user_id].append(new_address)
                print(f"💾 DEBUG: Saved address during checkout: {new_address['name']}")
                save_bot_data()
                
                # Update order state with saved address name
                order_address_state[user_id]['address_name'] = new_address['name']
            
            # Update checkout discounts
            cart_breakdown = calculate_cart_total_with_discounts(user_id)
            order_address_state[user_id].update({
                'checkout_discounts': cart_breakdown["discount_lines"],
                'checkout_subtotal': cart_breakdown["subtotal"],
                'checkout_total_discount': cart_breakdown["total_discount"],
                'checkout_final_total': cart_breakdown["final_total"]
            })
            
            print(f"💾 DEBUG: Placing order with saved address for user {user_id}")
            await place_order_with_address(query, context, user_id)
        else:
            print(f"🔴 DEBUG: No address state found for user {user_id}")
            await query.edit_message_text("❌ No delivery address found. Please try again.")
    
    elif data == "checkout_save_address_no":
        # User chose to skip saving and just place order (from checkout flow)
        await query.answer()
        print(f"⏭️ DEBUG: checkout_save_address_no clicked by user {user_id}")
        
        if user_id in order_address_state:
            # Update checkout discounts
            cart_breakdown = calculate_cart_total_with_discounts(user_id)
            order_address_state[user_id].update({
                'checkout_discounts': cart_breakdown["discount_lines"],
                'checkout_subtotal': cart_breakdown["subtotal"],
                'checkout_total_discount': cart_breakdown["total_discount"],
                'checkout_final_total': cart_breakdown["final_total"]
            })
            
            print(f"⏭️ DEBUG: Placing order without saving address for user {user_id}")
            await place_order_with_address(query, context, user_id)
        else:
            print(f"🔴 DEBUG: No address state found for user {user_id}")
            await query.edit_message_text("❌ No delivery address found. Please try again.")
    
    elif data == "order_meetup":
        # Handle meetup order - simple approach with manual coordination
        await query.answer()
        
        # Check if cart is not empty
        user_cart_items = user_cart.get(user_id, [])
        if not user_cart_items:
            await query.edit_message_text("❌ Your cart is empty! Add items first.")
            return
        
        total = sum(float(item.get('price', 0)) for item in user_cart_items)
        
        meetup_text = (
            f"🚗 **Meetup Order Option**\n\n"
            f"💡 **How it works:**\n"
            f"• Your order total: **${total:.2f}**\n\n"
            f"🤝 **Meetup Process:**\n"
            f"• Order will be processed normally\n"
            f"• Admin will receive special MEETUP notification\n"
            f"• We'll DM you to coordinate meetup location\n"
            f"• Meet driver at agreed location for quick pickup\n\n"
            f"⏱️ **Benefits:**\n"
            f"• Save money on your order\n"
            f"• Faster service when we're nearby\n"
            f"• Perfect for mobile customers\n\n"
            f"Ready to proceed?"
        )
        
        buttons = [
            [InlineKeyboardButton("✅ Place Meetup Order", callback_data="confirm_meetup_order")],
            [InlineKeyboardButton("🔙 Back to Delivery Options", callback_data="place_order")]
        ]
        
        await query.edit_message_text(
            meetup_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    elif data == "confirm_meetup_order":
        # Process meetup order - set special delivery_mode and apply incentive
        await query.answer()
        
        # Check if cart is not empty
        user_cart_items = user_cart.get(user_id, [])
        if not user_cart_items:
            await query.edit_message_text("❌ Your cart is empty! Add items first.")
            return
        
        # Merge meetup delivery info with stored checkout discounts
        # This prevents "fake" discounts from being applied if user won prizes between checkout and confirmation
        existing_checkout_data = order_address_state.get(user_id, {})
        order_address_state[user_id] = {
            **existing_checkout_data,  # Keep checkout discount data
            'address_name': 'Meetup Delivery',
            'address_text': 'Meetup location to be coordinated via DM',
            'delivery_mode': 'meetup'
        }
        
        # Process the meetup order
        await place_order_with_address(query, context, user_id)
    
    elif data == "order_mute_options":
        # Handle mute notification options from order confirmation screen
        await query.answer()
        current_settings = user_reup_settings.get(user_id, {})
        mute_days = current_settings.get('mute_days', 0)
        
        mute_text = (
            "🔕 **Notification Muting Options**\n\n"
            "📱 **How it works:**\n"
            "• Set a timer to mute delivery notifications for a few days\n"
            "• Perfect for when you're well-stocked and don't need alerts\n"
            "• Once you set a timer, every future order will auto-mute you for the same duration\n"
            "• You can change or disable this anytime in settings\n\n"
            "⏰ **Choose your mute duration:**"
        )
        
        # Create mute duration buttons (similar to existing system)
        mute_buttons = []
        
        # Row 1: 1-4 days
        mute_row1 = []
        for days in [1, 2, 3, 4]:
            button_text = f"{'✅ ' if days == mute_days else ''}{days} day{'s' if days != 1 else ''}"
            mute_row1.append(InlineKeyboardButton(button_text, callback_data=f"order_set_mute_{days}"))
        mute_buttons.append(mute_row1)
        
        # Row 2: 5-8 days
        mute_row2 = []
        for days in [5, 6, 7, 8]:
            button_text = f"{'✅ ' if days == mute_days else ''}{days} days"
            mute_row2.append(InlineKeyboardButton(button_text, callback_data=f"order_set_mute_{days}"))
        mute_buttons.append(mute_row2)
        
        # Row 3: Extended options
        mute_row3 = []
        for days in [10, 14, 21, 30]:
            button_text = f"{'✅ ' if days == mute_days else ''}{days} days"
            mute_row3.append(InlineKeyboardButton(button_text, callback_data=f"order_set_mute_{days}"))
        mute_buttons.append(mute_row3)
        
        # Back button
        mute_buttons.append([InlineKeyboardButton("🔙 Skip for now", callback_data="back_to_menu")])
        
        await query.edit_message_text(
            mute_text,
            reply_markup=InlineKeyboardMarkup(mute_buttons),
            parse_mode="Markdown"
        )
    
    elif data.startswith("order_set_mute_"):
        # Handle setting mute duration from order confirmation
        days = int(data.replace("order_set_mute_", ""))
        
        # Update user settings
        if user_id not in user_reup_settings:
            user_reup_settings[user_id] = {}
        
        user_reup_settings[user_id]['mute_days'] = days
        
        # Apply immediate mute
        mute_until = datetime.now() + timedelta(days=days)
        user_notification_mutes[user_id] = mute_until
        
        save_bot_data()  # Save the settings
        
        success_text = (
            f"✅ **Mute Settings Saved!**\n\n"
            f"🔕 **You've been muted for {days} day{'s' if days != 1 else ''}**\n"
            f"📅 **Until:** {mute_until.strftime('%B %d, %Y at %I:%M %p')}\n\n"
            f"🔄 **Auto-mute enabled:** Future orders will automatically mute you for {days} day{'s' if days != 1 else ''}\n\n"
            f"⚙️ You can change this anytime in 📍 Notification Settings\n\n"
            f"Thank you for your order! 🌿"
        )
        
        buttons = [
            [InlineKeyboardButton("🛍️ Continue", callback_data="browse_products")],
            [InlineKeyboardButton("📋 My Orders", callback_data="view_orders")],
            [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
        ]
        
        await query.edit_message_text(
            success_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
        
        print(f"🔕 User {user_id} set auto-mute to {days} days from order confirmation")
    
    elif data.startswith("select_region_"):
        # Set user region with instant visual feedback (pin moves to selected button)
        selected_region = data.replace("select_region_", "")
        old_region = user_regions.get(user_id, "Not Set")
        was_first_time = old_region == "Not Set"
        
        # Update region immediately
        user_regions[user_id] = selected_region
        save_bot_data()
        
        # INSTANT VISUAL FEEDBACK: Show lightweight toast
        await query.answer(f"✅ {selected_region}", show_alert=False)
        
        if was_first_time:
            # First-time region selection - show confirmation and auto-redirect to menu
            await query.edit_message_text(
                f"✅ **Welcome to TTK!**\n\n"
                f"📍 **Region Set:** {selected_region}\n\n"
                f"🔔 **You'll receive notifications for {selected_region}**\n"
                f"📱 **Ready to browse our products!**\n\n"
                f"Loading menu...",
                parse_mode="Markdown"
            )
            
            # Auto-show media-enhanced menu for first-time users
            import asyncio
            await asyncio.sleep(1.5)  # Brief delay for better UX
            
            # Use the media-enhanced menu function for consistent experience  
            await show_main_menu(query, context, user_id, is_callback=True)
        else:
            # INSTANT UPDATE: Re-render region selection screen with pin moved to new region
            await show_region_selection(query, user_id)
            print(f"📍 User {user_id} changed region: {old_region} → {selected_region}")

    # ========== Enhanced Quantity Handlers ==========
    elif data.startswith("qty_"):
        # Handle quantity selection from enhanced buttons
        # OPTIMIZATION: Answer query immediately for instant button feedback
        await query.answer("⏳ Adding to cart...")
        
        # DEBOUNCE: Prevent spam clicking
        click_key = (user_id, data)
        current_time = time.time()
        if click_key in last_button_click:
            time_since_last_click = current_time - last_button_click[click_key]
            if time_since_last_click < DEBOUNCE_SECONDS:
                print(f"🚫 DEBOUNCE: Ignored duplicate click from user {user_id} ({time_since_last_click:.2f}s ago)")
                return
        last_button_click[click_key] = current_time
        
        try:
            parts = data.split("_")
            if len(parts) >= 5:
                qty = parts[1]  # The quantity/type (8th, 7th, 1pc, etc)
                index = int(parts[-1])
                category = parts[-2]
                safe_name = "_".join(parts[2:-2])  # Product name
                
                # OPTIMIZATION: Use cached products instead of fetching again
                products_data = get_cached_products()
                if category in products_data and index < len(products_data[category]):
                    item = products_data[category][index]
                    
                    # Server-side validation: Reject disabled products
                    if not ensure_product_available(item, "quantity selection"):
                        await query.answer("❌ This product is currently out of stock and cannot be added to cart!", show_alert=True)
                        return
                    
                    # Initialize cart as list format (consistent with combos)
                    if user_id not in user_cart:
                        user_cart[user_id] = []
                    elif isinstance(user_cart[user_id], dict):
                        # Convert old dict cart to list format
                        old_cart = user_cart[user_id]
                        user_cart[user_id] = []
                        for old_item_key, old_quantity in old_cart.items():
                            user_cart[user_id].append({
                                "name": old_item_key,
                                "price": 50,  # Fallback price for legacy items
                                "quantity": str(old_quantity),
                                "is_combo": False
                            })
                    
                    cart = user_cart[user_id]
                    
                    # Get price using canonical pricing system
                    item_name = item['original_name']
                    original_price = get_canonical_price(item, qty, category)
                    
                    if original_price is None or original_price <= 0:
                        # Enhanced fallback pricing using database pricing templates for all categories
                        pricing_templates = get_pricing_templates()
                        if category == '🧪 Syrup':
                            # Use green preset as default for syrup fallback
                            syrup_prices = pricing_templates['syrup'].get('green', {})
                            qty_map = {'1l': '1line', '2l': '2line', '4l': '4lines', '8l': '8lines', 'pint': 'pint'}
                            preset_key = qty_map.get(qty, '1line')
                            original_price = syrup_prices.get(preset_key, syrup_prices.get('1line', 35))
                        elif category == '💊 Pills':
                            # Use 3-star preset as default for pills fallback
                            pills_prices = pricing_templates['pills'].get('3', {})
                            qty_str = str(qty)
                            if qty_str in pills_prices:
                                original_price = pills_prices[qty_str]
                            elif qty_str == '3':
                                original_price = pills_prices.get('1', 15) + pills_prices.get('2', 25)
                            elif qty_str == 'bulk':
                                original_price = pills_prices.get('5', 45) * 4
                            else:
                                original_price = pills_prices.get('1', 15)
                        elif category == '🌿 Flower':
                            if qty == '8th': original_price = 35
                            elif qty == '7th': original_price = 50
                            elif qty == 'half': original_price = 80
                            elif qty == 'oz': original_price = 160
                            elif qty == 'qp': original_price = 415  # Quarter Pound (4oz)
                            elif qty == '2oz': original_price = 230  # 2 ounces
                            else: original_price = 50
                        elif category == '🖊️ Carts':
                            if qty == '1pc': original_price = 40
                            elif qty == '2pc': original_price = 45
                            elif qty == '3pc': original_price = 50
                            elif qty == '10pc': original_price = 120
                            else: original_price = 40
                        elif category == '🍄 Shrooms':
                            if qty == '8th': original_price = 40
                            elif qty == 'half': original_price = 90
                            elif qty == 'oz': original_price = 180
                            elif qty == 'qp': original_price = 500  # Quarter Pound (4oz)
                            elif qty == '2oz': original_price = 280  # 2 ounces
                            else: original_price = 40
                        else:
                            original_price = 50  # Default fallback for unknown categories
                    
                    # Apply fire sale discount to get the actual cart price
                    item_price = get_fire_sale_discounted_price(original_price, qty)
                    
                    # Add to cart using new list-based structure
                    cart_item = {
                        "name": f"{item_name} ({qty})",
                        "price": item_price,  # This is now the discounted price
                        "original_price": original_price,  # Store original price for reference
                        "quantity": "1",
                        "is_combo": False,
                        "original_name": item_name,
                        "quantity_type": qty,
                        "category": category
                    }
                    
                    cart.append(cart_item)
                    print(f"💰 Added to cart: {item_name} ({qty}) = ${item_price}")
                    
                    # Show unified cart display similar to view_cart
                    # (Already answered query at start of qty_ block for instant feedback)
                    # Add fire sale header to cart if active
                    fire_sale_header = "🔥 **FIRE SALE ACTIVE - DISCOUNTED PRICES!** 🔥\n\n" if is_sale_active else ""
                    cart_text = f"✅ *Added to Cart!*\n\n🛒 *Your Cart:*\n\n{fire_sale_header}"
                    cart_total = 0
                    
                    # Handle list-based cart structure
                    for item_data in cart:
                        if isinstance(item_data, dict):
                            # New cart structure with detailed item data
                            item_name_display = item_data.get('name', 'Unknown Item')
                            item_price_display = item_data.get('price', 0)
                            item_quantity_display = item_data.get('quantity', '1')
                            item_category_display = item_data.get('category', 'Unknown')
                            is_combo = item_data.get('is_combo', False)
                            
                            # Get category-specific emoji
                            if is_combo:
                                quantity_emoji = '🎉'
                            else:
                                quantity_emoji = get_category_emoji(item_category_display)
                            
                            if is_combo:
                                # Special display for combo items
                                original_price = item_data.get('original_price', item_price_display)
                                savings = item_data.get('savings', 0)
                                cart_text += f"🎉 **{item_name_display}**\n"
                                cart_text += f"   {quantity_emoji} {item_quantity_display}\n"
                                cart_text += f"   💰 ${item_price_display} (was ${original_price}, saved ${savings})\n\n"
                            else:
                                # Regular item display with category-specific emoji
                                cart_text += f"• {quantity_emoji} **{item_name_display}**\n"
                                
                                # Show fire sale pricing if active and original price exists
                                original_item_price = item_data.get('original_price')
                                if is_sale_active and original_item_price and original_item_price != item_price_display:
                                    original_with_strike = apply_strikethrough(f"${original_item_price}")
                                    cart_text += f"   {item_quantity_display} 💰 {original_with_strike} ${item_price_display} 🔥\n\n"
                                else:
                                    cart_text += f"   {item_quantity_display} 💰 ${item_price_display}\n\n"
                            
                            cart_total += item_price_display
                        else:
                            # Legacy cart format fallback
                            cart_text += f"• {item_data}\n"
                    
                    # Calculate final total with minimum order check
                    if cart_total > 0:
                        cart_text += f"💰 **Total: ${cart_total:.2f}**\n"
                        cart_text += f"📏 **Minimum Order: ${minimum_order_amount:.2f}** "
                        
                        if cart_total >= minimum_order_amount:
                            cart_text += "✅\n"
                            cart_text += f"\n💡 *Save $2-$10 or get freebies with meetup orders!*"
                        else:
                            delta_needed = minimum_order_amount - cart_total
                            cart_text += f"❌\n💡 **Add ${delta_needed:.2f} more** to reach minimum"
                    
                    # Streamlined checkout flow - show delivery/meetup options immediately
                    cart_buttons = []
                    
                    # Continue Shopping at the top
                    cart_buttons.append([InlineKeyboardButton("🛍️ Continue", callback_data="browse_products")])
                    
                    # Delivery/Meetup options in the middle (only if cart meets minimum)
                    if cart_total >= minimum_order_amount:
                        cart_buttons.append([InlineKeyboardButton("🚚 Delivery", callback_data="checkout_delivery")])
                        cart_buttons.append([InlineKeyboardButton("🤝 Meetup", callback_data="checkout_meetup")])
                    
                    # Clear Cart at the bottom
                    cart_buttons.append([InlineKeyboardButton("🗑️ Clear Cart", callback_data="clear_cart")])
                    
                    # Handle media messages - send new message instead of edit
                    try:
                        await query.edit_message_text(
                            cart_text,
                            reply_markup=InlineKeyboardMarkup(cart_buttons),
                            parse_mode="Markdown"
                        )
                    except Exception as e:
                        if "There is no text in the message to edit" in str(e):
                            # Message has media, send new message instead
                            await context.bot.send_message(
                                chat_id=query.message.chat_id,
                                text=cart_text,
                                reply_markup=InlineKeyboardMarkup(cart_buttons),
                                parse_mode="Markdown"
                            )
                        else:
                            raise e
        except (ValueError, IndexError, KeyError) as e:
            print(f"❌ Error parsing enhanced quantity select: {data}, error: {e}")
            await query.answer("❌ Error adding item to cart")
            
    elif data.startswith("bulk_"):
        # Handle bulk options
        try:
            parts = data.split("_")
            if len(parts) >= 5:
                bulk_type = parts[1]  # flower, cart, pills, etc
                index = int(parts[-1])
                category = parts[-2]
                safe_name = "_".join(parts[2:-2])
                
                products_data = get_products_for_user(user_id)
                if category in products_data and index < len(products_data[category]):
                    item = products_data[category][index]
                    
                    if bulk_type == "flower":
                        bulk_text = "⏳ Bulk flower/shroom options:\n• 2oz 🍑\n• QP 🍔\n• HP 🍽️\n\nNote: Expect slightly longer ETA if we're already on the road."
                    elif bulk_type == "cart":
                        bulk_text = "⏳ Bulk cart packs:\n• 5pc\n• 10pc\n• 25pc\n• 50pc"
                    elif bulk_type == "pills":
                        bulk_text = "⏳ Bulk pill packs:\n• 10\n• 20\n• 30\n• 50\n• 100"
                    else:
                        bulk_text = "⏳ Bulk options available. Contact for pricing."
                    
                    buttons = [
                        [InlineKeyboardButton("📞 Contact for Bulk Pricing", callback_data="contact_bulk")],
                        [InlineKeyboardButton("🔙 Back to Product", callback_data=f"product_{category}_{index}")]
                    ]
                    
                    # Handle media messages - send new message instead of edit if needed
                    try:
                        await query.edit_message_text(
                            f"*{item['original_name']}* - Bulk Options\n\n{bulk_text}",
                            reply_markup=InlineKeyboardMarkup(buttons),
                            parse_mode="Markdown"
                        )
                    except Exception as e:
                        if "There is no text in the message to edit" in str(e):
                            # Message has media, send new message instead
                            await context.bot.send_message(
                                chat_id=query.message.chat_id,
                                text=f"*{item['original_name']}* - Bulk Options\n\n{bulk_text}",
                                reply_markup=InlineKeyboardMarkup(buttons),
                                parse_mode="Markdown"
                            )
                        else:
                            raise e
        except (ValueError, IndexError, KeyError) as e:
            print(f"❌ Error parsing bulk select: {data}, error: {e}")
            await query.answer("❌ Error processing bulk request")
            
    elif data == "contact_bulk":
        await query.edit_message_text("📞 For bulk pricing and availability, please contact:\n\nAdmin: @YourUsername\n\nWe offer competitive bulk rates for all product categories!")

    # =================== NEW: Combo Template Action Handlers ===================
    elif data.startswith("edit_template_"):
        template_id = int(data.replace("edit_template_", ""))
        if template_id < len(combo_templates):
            template = combo_templates[template_id]
            
            edit_actions = [
                [InlineKeyboardButton("💰 Edit Discount Amount", callback_data=f"edit_discount_{template_id}")],
                [InlineKeyboardButton("🔄 Toggle Enable/Disable", callback_data=f"toggle_template_{template_id}")],
                [InlineKeyboardButton("🗑️ Delete Template", callback_data=f"delete_template_{template_id}")],
                [InlineKeyboardButton("🔙 Back", callback_data="admin_edit_combo_templates")]
            ]
            
            await query.edit_message_text(
                f"✏️ **Edit Template: {template['name']}**\n\n"
                f"📝 Name: {template['name']}\n"
                f"🏷️ Categories: {', '.join(template['categories'])}\n"
                f"💰 Discount: ${template['discount_amount']}\n"
                f"📊 Products: {template['min_products']}-{template['max_products']}\n\n"
                f"**Choose what to edit:**",
                reply_markup=InlineKeyboardMarkup(edit_actions),
                parse_mode="Markdown"
            )
    
    elif data.startswith("toggle_template_"):
        template_id = int(data.replace("toggle_template_", ""))
        if template_id < len(combo_templates):
            template = combo_templates[template_id]
            
            # Toggle enabled status
            template['enabled'] = not template.get('enabled', True)
            new_status = "enabled" if template['enabled'] else "disabled"
            
            save_bot_data()  # Save changes
            
            await query.answer(f"✅ Template '{template['name']}' {new_status}!")
            
            # Refresh the toggle interface
            toggle_buttons = []
            for i, tmpl in enumerate(combo_templates):
                current_status = "✅ Enabled" if tmpl.get('enabled', True) else "❌ Disabled"
                toggle_buttons.append([InlineKeyboardButton(f"{current_status} {tmpl['name']}", callback_data=f"toggle_template_{i}")])
            
            toggle_buttons.append([InlineKeyboardButton("🔙 Back", callback_data="admin_template_manager")])
            
            await query.edit_message_text(
                f"🔄 **Enable/Disable Templates**\n\n"
                f"Click to toggle template status:",
                reply_markup=InlineKeyboardMarkup(toggle_buttons),
                parse_mode="Markdown"
            )
    
    elif data.startswith("toggle_product_"):
        # INSTANT FEEDBACK: Answer query immediately before heavy operations
        await query.answer("🔄 Toggling...")
        
        # Parse callback data: toggle_product_{category}_{index}
        parts = data.replace("toggle_product_", "").split("_")
        if len(parts) >= 2:
            # Reconstruct category name (may contain underscores or spaces)
            category = "_".join(parts[:-1])  # All parts except the last one
            product_index = int(parts[-1])  # Last part is the index
            
            # Load fresh data from database (prevents stale data bugs)
            fresh_products = load_products_from_database()
            
            if category in fresh_products and product_index < len(fresh_products[category]):
                product = fresh_products[category][product_index]
                
                # Toggle disabled status
                new_disabled_status = not product.get('disabled', False)
                new_status = "OUT OF STOCK" if new_disabled_status else "Available"
                
                # DATABASE UPDATE: Save to database instead of in-memory save_bot_data()
                success = update_product_in_database(category, product_index, {'disabled': new_disabled_status})
                
                if success:
                    print(f"🔄 TOGGLE: {product['name']} is now {new_status} (disabled={new_disabled_status})")
                    
                    # Refresh the toggle interface with fresh database data
                    fresh_products = load_products_from_database()
                    
                    # CRITICAL: Update in-memory cache so other flows see the change immediately
                    fallback_products = fresh_products
                    toggle_buttons = []
                    
                    for cat, products in fresh_products.items():
                        for i, prod in enumerate(products):
                            current_status = "❌ OUT OF STOCK" if prod.get('disabled', False) else "✅ Available"
                            product_name = prod['name'][:25]  # Truncate long names
                            toggle_buttons.append([InlineKeyboardButton(
                                f"{current_status} {product_name}", 
                                callback_data=f"toggle_product_{cat}_{i}"
                            )])
                    
                    toggle_buttons.append([InlineKeyboardButton("🔙 Back", callback_data="admin_product_manager")])
                    
                    await query.edit_message_text(
                        f"🔄 **Enable/Disable Products**\n\n"
                        f"Click to toggle product availability:\n\n"
                        f"✅ {product['name']} is now **{new_status}**!",
                        reply_markup=InlineKeyboardMarkup(toggle_buttons),
                        parse_mode="Markdown"
                    )
                else:
                    print(f"❌ TOGGLE FAILED: Could not update {product['name']} in database")
                    await query.edit_message_text(
                        f"❌ **Error**\n\nFailed to update product. Please try again.",
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="admin_toggle_products")]]),
                        parse_mode="Markdown"
                    )
    
    elif data.startswith("delete_template_"):
        template_id = int(data.replace("delete_template_", ""))
        if template_id < len(combo_templates):
            template = combo_templates[template_id]
            
            # Confirm deletion
            confirm_buttons = [
                [InlineKeyboardButton("🗑️ YES, DELETE", callback_data=f"confirm_template_delete_{template_id}")],
                [InlineKeyboardButton("❌ Cancel", callback_data="admin_delete_combo_templates")]
            ]
            
            await query.edit_message_text(
                f"⚠️ **Confirm Deletion**\n\n"
                f"**Template:** {template['name']}\n"
                f"**Categories:** {', '.join(template['categories'])}\n"
                f"**Discount:** ${template['discount_amount']}\n\n"
                f"This action **CANNOT** be undone!\n\n"
                f"Are you sure you want to delete this template?",
                reply_markup=InlineKeyboardMarkup(confirm_buttons),
                parse_mode="Markdown"
            )
    
    elif data.startswith("confirm_template_delete_"):
        template_id = int(data.replace("confirm_template_delete_", ""))
        if template_id < len(combo_templates):
            template_name = combo_templates[template_id]['name']
            
            # Delete the template
            del combo_templates[template_id]
            save_bot_data()  # Save changes
            
            await query.answer(f"🗑️ Template '{template_name}' deleted!")
            
            # Return to template manager
            await query.edit_message_text(
                f"✅ **Template Deleted**\n\n"
                f"Template '{template_name}' has been removed.\n\n"
                f"Returning to Template Manager...",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Manager", callback_data="admin_template_manager")]]),
                parse_mode="Markdown"
            )

    # =================== Template Editing Handlers ===================
    elif data.startswith("edit_discount_"):
        template_id = int(data.replace("edit_discount_", ""))
        if template_id < len(combo_templates):
            template = combo_templates[template_id]
            
            # Start discount editing session
            combo_template_sessions[user_id] = {
                'step': 'edit_discount',
                'template_id': template_id,
                'template_data': template.copy()
            }
            
            await query.edit_message_text(
                f"💰 **Edit Discount: {template['name']}**\n\n"
                f"📊 **Current Discount:** ${template['discount_amount']}\n\n"
                f"**New Discount Amount (in dollars):**\n"
                f"Enter a number between 1-99\n\n"
                f"💡 **Examples:** 15, 20, 25\n\n"
                f"Type new discount amount:",
                parse_mode="Markdown"
            )

    # =================== Template Category Selection Handlers ===================
    elif data.startswith("template_cat_"):
        user_id = query.from_user.id
        
        if user_id not in combo_template_sessions:
            await query.answer("❌ Session expired. Please start again.", show_alert=True)
            return
            
        session = combo_template_sessions[user_id]
        template_data = session['template_data']
        
        if data == "template_cat_done":
            # Finish category selection and move to discount step
            if len(template_data['categories']) < 2:
                await query.answer("❌ Please select at least 2 categories!", show_alert=True)
                return
                
            session['step'] = 'discount'
            
            categories_text = " + ".join(template_data['categories'])
            await query.edit_message_text(
                f"🎯 **Create Combo Template - Step 4/4**\n\n"
                f"✅ **Name:** {template_data['name']}\n"
                f"✅ **Description:** {template_data['description']}\n"
                f"✅ **Categories:** {categories_text}\n\n"
                f"**Discount Amount:**\n"
                f"Enter discount amount in dollars (1-99)\n\n"
                f"💡 **Examples:**\n"
                f"• $15 = $15 off total combo price\n"
                f"• $20 = $20 off total combo price\n\n"
                f"Type discount amount (1-99):",
                parse_mode="Markdown"
            )
        else:
            # Toggle category selection
            category = data.replace("template_cat_", "")
            
            if category in template_data['categories']:
                # Remove category
                template_data['categories'].remove(category)
            else:
                # Add category (max 3)
                if len(template_data['categories']) >= 3:
                    await query.answer("❌ Maximum 3 categories allowed!", show_alert=True)
                    return
                template_data['categories'].append(category)
            
            # Update the interface with dynamic category detection
            available_categories, _ = get_available_categories_for_combos(user_id, is_admin=True)
            category_buttons = []
            for cat in available_categories:
                selected = "✅ " if cat in template_data['categories'] else ""
                category_buttons.append([InlineKeyboardButton(f"{selected}{cat}", callback_data=f"template_cat_{cat}")])
            
            # Enable done button if 2+ categories selected
            done_text = "✅ Done (Categories Selected)" if len(template_data['categories']) >= 2 else "❌ Done (Need 2+ categories)"
            category_buttons.append([InlineKeyboardButton(done_text, callback_data="template_cat_done")])
            
            await query.edit_message_text(
                f"🎯 **Create Combo Template - Step 3/4**\n\n"
                f"✅ **Name:** {template_data['name']}\n"
                f"✅ **Description:** {template_data['description']}\n\n"
                f"**Product Categories:**\n"
                f"Select 2-3 categories for this combo template\n\n"
                f"**Selected ({len(template_data['categories'])}/3):** {', '.join(template_data['categories']) if template_data['categories'] else 'None'}\n\n"
                f"Click categories to add/remove:",
                reply_markup=InlineKeyboardMarkup(category_buttons),
                parse_mode="Markdown"
            )

# ========== Quantity Keyboard Functions ==========
def extract_price_from_line(price_line, emoji):
    """Extract price from a price line that contains the specified emoji"""
    if emoji in price_line:
        price_match = re.search(r'\$([0-9,]+)', price_line)
        if price_match:
            return f"${price_match.group(1)}"
    return None

def get_quantity_keyboard(product_name: str, product_prices=None):
    """Get quantity options with pricing based on automatic product categorization"""
    name = product_name.lower()
    
    # Use auto-categorization to determine product type
    category = get_category(product_name)
    
    # Extract prices from product data
    prices = {}
    if product_prices:
        for price_line in product_prices:
            # Extract prices for different emojis/quantities
            if "🎱" in price_line:  # 8th
                prices['8th'] = extract_price_from_line(price_line, "🎱")
            elif "🪙" in price_line:  # 7th
                prices['7th'] = extract_price_from_line(price_line, "🪙")
            elif "🥝" in price_line:  # Half
                prices['half'] = extract_price_from_line(price_line, "🥝")
            elif "🧅" in price_line and "🧅🧅" not in price_line:  # Single ounce
                prices['ounce'] = extract_price_from_line(price_line, "🧅")
            elif re.search(r"\b1\s*pc\b", price_line, re.I):  # Cart 1pc - new format
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['1pc'] = f"${price_match.group(1)}" if price_match else ""
            elif re.search(r"\b2\s*pc\b", price_line, re.I):  # Cart 2pc - new format
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['2pc'] = f"${price_match.group(1)}" if price_match else ""
            elif re.search(r"\b3\s*pc\b", price_line, re.I):  # Cart 3pc - new format
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['3pc'] = f"${price_match.group(1)}" if price_match else ""
            elif re.search(r"\b4\s*pc\b", price_line, re.I):  # Cart 4pc - new format
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['4pc'] = f"${price_match.group(1)}" if price_match else ""
            elif re.search(r"\b5\s*pc\b", price_line, re.I):  # Cart 5pc - new format
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['5pc'] = f"${price_match.group(1)}" if price_match else ""
            elif "10pc" in price_line:  # Cart 10pc - new format
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['10pc'] = f"${price_match.group(1)}" if price_match else ""
            elif "25pc" in price_line:  # Cart 25pc - new format
                price_match = re.search(r'\$([0-9,]+)', price_line)
                prices['25pc'] = f"${price_match.group(1)}" if price_match else ""
            elif "1 for" in price_line:  # Cart 1pc - old format fallback
                prices['1pc'] = extract_price_from_line(price_line, "1 for")
            elif "2 for" in price_line:  # Cart 2pc - old format fallback
                prices['2pc'] = extract_price_from_line(price_line, "2 for")
            elif "3 for" in price_line:  # Cart 3pc - old format fallback
                prices['3pc'] = extract_price_from_line(price_line, "3 for")
            elif "4 for" in price_line:  # Cart 4pc - old format fallback
                prices['4pc'] = extract_price_from_line(price_line, "4 for")
    
    # Shrooms (🍄 emoji in name)
    if category == "🍄 Shrooms":
        return InlineKeyboardMarkup([
            [InlineKeyboardButton(f"8th 🎱 {prices.get('8th', '')}".strip(), callback_data="qty_3.5")],
            [InlineKeyboardButton(f"7th 🪙 {prices.get('7th', '')}".strip(), callback_data="qty_7")],
            [InlineKeyboardButton(f"Half 🥝 {prices.get('half', '')}".strip(), callback_data="qty_14")],
            [InlineKeyboardButton(f"Ounce 🧅 {prices.get('ounce', '')}".strip(), callback_data="qty_28")],
            [InlineKeyboardButton("Bulk Options 📦", callback_data="bulk_flower")],
        ])

    # Carts (1g or 2g in name)
    elif category == "🖊️ Carts":
        buttons = []
        # Add individual cart options
        if prices.get('1pc'):
            buttons.append([InlineKeyboardButton(f"1pc {prices.get('1pc')}".strip(), callback_data="qty_1")])
        if prices.get('2pc'):
            buttons.append([InlineKeyboardButton(f"2pc {prices.get('2pc')}".strip(), callback_data="qty_2")])
        if prices.get('3pc'):
            buttons.append([InlineKeyboardButton(f"3pc {prices.get('3pc')}".strip(), callback_data="qty_3")])
        if prices.get('4pc'):
            buttons.append([InlineKeyboardButton(f"4pc {prices.get('4pc')}".strip(), callback_data="qty_4")])
        if prices.get('5pc'):
            buttons.append([InlineKeyboardButton(f"5pc {prices.get('5pc')}".strip(), callback_data="qty_5")])
        
        # Add bulk options if available
        bulk_options = []
        if prices.get('10pc'):
            bulk_options.append(f"10pc {prices.get('10pc')}")
        if prices.get('25pc'):
            bulk_options.append(f"25pc {prices.get('25pc')}")
        
        if bulk_options:
            buttons.append([InlineKeyboardButton("Bulk 📦", callback_data="bulk_carts")])
        
        # Fallback if no prices found
        if not buttons:
            buttons = [
                [InlineKeyboardButton("1pc", callback_data="qty_1")],
                [InlineKeyboardButton("2pc", callback_data="qty_2")],
                [InlineKeyboardButton("3pc", callback_data="qty_3")],
                [InlineKeyboardButton("4pc", callback_data="qty_4")],
                [InlineKeyboardButton("Bulk Options 📦", callback_data="bulk_carts")],
            ]
        
        return InlineKeyboardMarkup(buttons)

    # Flower (default category)
    elif category == "🌿 Flower":
        return InlineKeyboardMarkup([
            [InlineKeyboardButton(f"8th 🎱 {prices.get('8th', '')}".strip(), callback_data="qty_3.5")],
            [InlineKeyboardButton(f"7th 🪙 {prices.get('7th', '')}".strip(), callback_data="qty_7")],
            [InlineKeyboardButton(f"Half 🥝 {prices.get('half', '')}".strip(), callback_data="qty_14")],
            [InlineKeyboardButton(f"Ounce 🧅 {prices.get('ounce', '')}".strip(), callback_data="qty_28")],
            [InlineKeyboardButton("Bulk Options 📦", callback_data="bulk_flower")],
        ])

    # Syrup (keyword detection)
    elif any(x in name for x in ["syrup", "line", "lean"]):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("1 Line", callback_data="qty_1line")],
            [InlineKeyboardButton("2 Lines", callback_data="qty_2line")],
            [InlineKeyboardButton("4 Lines", callback_data="qty_4line")],
            [InlineKeyboardButton("8 Lines", callback_data="qty_8line")],
            [InlineKeyboardButton("Pint 🧃", callback_data="qty_pint")],
        ])

    # Pills (keyword detection)
    elif any(x in name for x in ["pill", "tabs", "bar", "perc", "oxy", "xan"]):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("1", callback_data="qty_1pill"), InlineKeyboardButton("2", callback_data="qty_2pill"), InlineKeyboardButton("3", callback_data="qty_3pill")],
            [InlineKeyboardButton("5 (Bulk)", callback_data="qty_5pill")],
            [InlineKeyboardButton("10", callback_data="qty_10pill"), InlineKeyboardButton("20", callback_data="qty_20pill")],
            [InlineKeyboardButton("30", callback_data="qty_30pill"), InlineKeyboardButton("50", callback_data="qty_50pill")],
            [InlineKeyboardButton("100", callback_data="qty_100pill")],
        ])

    # Fallback
    else:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("1", callback_data="qty_1")],
            [InlineKeyboardButton("2", callback_data="qty_2")],
            [InlineKeyboardButton("3", callback_data="qty_3")],
        ])

def get_bulk_quantity_keyboard(product_type: str):
    if product_type == "flower":
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("2oz 🧅🧅", callback_data="qty_56")],
            [InlineKeyboardButton("QP 🍔", callback_data="qty_qp")],
            [InlineKeyboardButton("HP 🍽", callback_data="qty_hp")],
        ])
    elif product_type == "carts":
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("5pc", callback_data="qty_5")],
            [InlineKeyboardButton("10pc", callback_data="qty_10")],
            [InlineKeyboardButton("25pc", callback_data="qty_25")],
            [InlineKeyboardButton("50pc", callback_data="qty_50")],
        ])
    return InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="back")]])

def get_bulk_warning():
    return (
        "🚨 Please expect slightly longer ETA times. If we're on the road already, we may need to make a pit stop at the trap to fulfill your bulk order."
    )

# ========== Re-Up Notification System ==========
async def send_reup_notification(region_name: str, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Send re-up notification to users in a region with throttling and mute checking"""
    now = datetime.now()
    last_sent = region_last_reup_sent.get(region_name)

    if last_sent and now - last_sent < REGION_REUP_TIMEOUT:
        # Skip sending if already sent recently
        print(f"⏳ Reup notification for {region_name} skipped - sent {(now - last_sent).total_seconds()/60:.1f} min ago")
        return False

    # Send to all users in this region
    notification_count = 0
    muted_count = 0
    
    for user_id, reg in user_regions.items():
        if reg == region_name:
            # Check if user is muted
            if is_user_muted(user_id):
                muted_count += 1
                print(f"🔕 Skipping reup notification to user {user_id} - currently muted")
                continue
            
            try:
                await context.bot.send_message(
                    chat_id=user_id, 
                    text=f"🚗 *We're heading to {region_name}!*\n\nRunning low? Check /menu for a reup.",
                    parse_mode="Markdown"
                )
                notification_count += 1
            except Exception as e:
                print(f"⚠️ Failed to notify user {user_id} for reup: {e}")

    region_last_reup_sent[region_name] = now
    result_msg = f"✅ Sent reup notification to {notification_count} users in {region_name}"
    if muted_count > 0:
        result_msg += f" ({muted_count} users skipped - muted)"
    print(result_msg)
    return True

async def place_order_with_address(query, context, user_id):
    """Handle order placement with address from callback"""
    # Check if shop is open before processing order
    if not is_shop_open:
        await query.edit_message_text(
            "🔴 **SHOP TEMPORARILY CLOSED** 🔴\n\n"
            "We're currently closed for business.\n\n"
            "🔍 You can still browse our menu and check prices\n"
            "🛒 But ordering is temporarily disabled\n\n"
            "We'll notify you when we reopen!",
            parse_mode="Markdown"
        )
        return
    
    cart = user_cart.get(user_id, [])
    
    if not cart:
        await query.edit_message_text("🛒 Your cart is empty.")
        return
    
    if user_id not in order_address_state:
        await query.edit_message_text("❌ No delivery address selected. Please try again.")
        return
    
    address_info = order_address_state[user_id]
    await finalize_order_with_address(query, context, user_id, cart, address_info, is_callback=True)

async def place_order_with_address_direct(update, context, user_id):
    """Handle order placement with address from direct message"""
    # Check if shop is open before processing order
    if not is_shop_open:
        await update.message.reply_text(
            "🔴 **SHOP TEMPORARILY CLOSED** 🔴\n\n"
            "We're currently closed for business.\n\n"
            "🔍 You can still browse our menu and check prices\n"
            "🛒 But ordering is temporarily disabled\n\n"
            "We'll notify you when we reopen!",
            parse_mode="Markdown"
        )
        return
    
    cart = user_cart.get(user_id, [])
    
    if not cart:
        await update.message.reply_text("🛒 Your cart is empty.")
        return
    
    if user_id not in order_address_state:
        await update.message.reply_text("❌ No delivery address selected. Please try again.")
        return
    
    address_info = order_address_state[user_id]
    await finalize_order_with_address(update, context, user_id, cart, address_info, is_callback=False)

async def finalize_order_with_address(update_or_query, context, user_id, cart, address_info, is_callback=True):
    """Finalize order placement with delivery address"""
    # Use canonical pricing system for accurate, consistent pricing
    products_data = get_products_for_user(user_id)
    product_prices = build_product_price_map(products_data)
    
    # Template-based combos are handled dynamically in cart calculations
    
    # Use centralized cart sanitization before checkout
    valid_cart, removed_items, total_removed = sanitize_cart(user_id)
    
    # If disabled products were found, notify user
    if total_removed > 0:
        error_text = (
            f"⚠️ **Cart Updated**\n\n"
            f"The following items were removed from your cart because they're out of stock:\n\n"
            f"{''.join([f'• {item}' + chr(10) for item in removed_items])}\n"
            f"📦 **{total_removed}** item(s) removed\n"
            f"🛒 **{len(valid_cart)}** item(s) remaining in cart\n\n"
        )
        
        # If no valid items remain, stop order processing
        if not valid_cart:
            error_text += "Your cart is now empty. Please add items before placing an order."
            if is_callback:
                await update_or_query.edit_message_text(
                    error_text,
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🛍️ Browse Products", callback_data="browse_products")]])
                )
            else:
                await update_or_query.message.reply_text(
                    error_text,
                    parse_mode="Markdown"
                )
            return
        else:
            error_text += "Proceeding with order for remaining items..."
    
    # Use the sanitized cart for order processing
    cart = valid_cart
    
    # Calculate total with error handling (list-based cart)
    total = 0.0
    failed_items = []
    
    for item_data in cart:
        if isinstance(item_data, dict):
            # New cart structure with detailed item data
            item_price = item_data.get('price', 0)
            is_combo = item_data.get('is_combo', False)
            item_name = item_data.get('name', 'Unknown Item')
            
            total += item_price
            print(f"💰 Item pricing: {item_name} = ${item_price}")
            
        elif item_data.startswith("🎮 ") and ":" in item_data:
            # Handle interactive combo items
            # Format: "🎮 Flower + Cart Combo: White Cherry Gelato (oz) + Ghost 2G👻 (1pc)"
            try:
                # Combo handling (fallback for old data)
                combo_type_part = item_data.split(":")[0].replace("🎮 ", "")
                discount_amount = 10  # Fallback default
                
                # Parse individual products from the combo using canonical pricing
                products_part = item_data.split(": ")[1]
                individual_products = products_part.split(" + ")
                
                combo_total = 0
                for product_desc in individual_products:
                    # Extract product name and quantity
                    if "(" in product_desc and ")" in product_desc:
                        product_name = product_desc.split(" (")[0].strip()
                        quantity_part = product_desc.split("(")[-1].replace(")", "").strip()
                        
                        # Find the product in our data to get accurate pricing
                        for category, items in products_data.items():
                            for item in items:
                                if product_name in item['original_name']:
                                    price = get_canonical_price(item, quantity_part, category)
                                    if price:
                                        combo_total += price
                                        break
                            else:
                                continue
                            break
                
                # Apply combo discount
                if combo_total > 0:
                    discounted_price = max(1, int(combo_total - discount_amount))
                    total += discounted_price
                    print(f"💰 Combo pricing: {item_data} = ${discounted_price} (${combo_total} - ${discount_amount} = ${combo_total - discount_amount} savings)")
                else:
                    print(f"❌ Failed to calculate combo total for {item_data}: combo_total={combo_total}")
                    failed_items.append(item_data)
                
            except Exception as e:
                print(f"❌ Error calculating combo price for {item_data}: {e}")
                failed_items.append(item_data)
        else:
            print(f"❌ No price found for item: {item_data}")
            failed_items.append(item_data)
    
    # Apply meetup discount if applicable
    original_total = total
    meetup_savings = 0
    if address_info.get('delivery_mode') == 'meetup' and 'meetup_savings' in address_info:
        meetup_savings = address_info['meetup_savings']
        total = total - meetup_savings  # Apply discount (validation will handle minimum)
        print(f"🚗 Meetup discount applied: ${original_total:.2f} - ${meetup_savings} = ${total:.2f}")
    
    # Validate total and prevent problematic orders
    if total <= 0 or failed_items:
        error_msg = f"❌ **Cannot Place Order**\n\n"
        if total <= 0 and meetup_savings == 0:
            # True pricing error (not caused by discount)
            error_msg += f"Order total is $0.00 - this indicates a pricing calculation error.\n\n"
        elif total <= 0 and meetup_savings > 0:
            # Discount made order free/negative - legitimate but restricted
            error_msg += f"Meetup discount (${meetup_savings}) makes your order ${total:.2f}.\n"
            error_msg += f"Minimum order total is $1.00. Please add more items or choose regular delivery.\n\n"
        if failed_items:
            error_msg += f"**Failed to price these items:**\n"
            for item in failed_items:
                error_msg += f"• {item}\n"
            error_msg += f"\n"
        error_msg += f"Please remove these items and try again, or contact support.\n\n"
        error_msg += f"**Debug Info:**\n"
        error_msg += f"Cart items: {len(cart)}\n"
        error_msg += f"Total before validation: ${total:.2f}"
        
        if is_callback:
            await update_or_query.edit_message_text(
                error_msg,
                parse_mode="Markdown"
            )
        else:
            await update_or_query.message.reply_text(
                error_msg,
                parse_mode="Markdown"
            )
        return
    
    # Ensure minimum order total after validation  
    if total < 1:
        total = 1.00
        print(f"🚗 Clamped final total to minimum: $1.00")
    
    # Create order
    order_id = str(random.randint(100000, 999999))
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    
    # Get user info
    user_region = user_regions.get(user_id, "Not Set")
    user_name = "Unknown User"
    
    # Try to get user name from update
    try:
        if is_callback:
            user_name = update_or_query.from_user.first_name or "Unknown User"
        else:
            user_name = update_or_query.message.from_user.first_name or "Unknown User"
    except:
        pass
    
    # Store order with delivery address and meetup data
    order_data = {
        'order_id': order_id,
        'user_id': user_id,
        'user_name': user_name,
        'items': [item.get('name', str(item)) if isinstance(item, dict) else str(item) for item in cart],
        'quantities': cart,
        'total': f"{total:.2f}",
        'pre_discount_total': f"{original_total:.2f}" if meetup_savings > 0 else f"{total:.2f}",
        'meetup_savings': f"{meetup_savings:.2f}" if meetup_savings > 0 else "0.00",
        'delivery_mode': address_info.get('delivery_mode', 'delivery'),
        'timestamp': timestamp,
        'status': 'pending',
        'region': user_region,
        'delivery_address': {
            'name': address_info['address_name'],
            'address': address_info['address_text']
        },
        'is_conditional': context.user_data.get('is_conditional', False)
    }
    
    # =================== SPIN DISCOUNT PRIZE CONSUMPTION ===================
    # CRITICAL FIX: Use stored checkout discounts to prevent "fake" discounts
    # Check if we have stored checkout discount data from the checkout screen
    if 'checkout_discounts' in address_info:
        # Use the exact discounts shown at checkout
        spin_discounts_applied = address_info['checkout_discounts']
        total_spin_discount = address_info['checkout_total_discount']
        cart_breakdown = {
            'subtotal': address_info['checkout_subtotal'],
            'discount_lines': spin_discounts_applied,
            'total_discount': total_spin_discount,
            'final_total': address_info['checkout_final_total']
        }
        print(f"💎 Using stored checkout discounts: {len(spin_discounts_applied)} prize(s) worth ${total_spin_discount:.2f}")
    else:
        # Fallback: Recalculate if no stored data (for backward compatibility)
        cart_breakdown = calculate_cart_total_with_discounts(user_id)
        spin_discounts_applied = cart_breakdown["discount_lines"]
        total_spin_discount = cart_breakdown["total_discount"]
        print(f"⚠️ No stored checkout data - recalculating discounts (fallback mode)")
    
    # Mark prizes as consumed and add to order data
    if spin_discounts_applied:
        for discount_line in spin_discounts_applied:
            prize_id = discount_line["id"]
            applied_amount = discount_line["amount"]
            mark_prize_consumed(prize_id, order_id, applied_amount)
        
        # Update order data to include spin discount information
        order_data['spin_discount'] = f"{total_spin_discount:.2f}"
        order_data['spin_prizes_used'] = len(spin_discounts_applied)
        
        # Adjust the order total to reflect spin discounts
        order_data['total'] = f"{cart_breakdown['final_total']:.2f}"
        order_data['pre_spin_total'] = f"{cart_breakdown['subtotal']:.2f}"
        print(f"🎁 Applied {len(spin_discounts_applied)} spin discount(s) totaling ${total_spin_discount:.2f} to order {order_id}")
    
    # Add to user orders
    if user_id not in user_orders:
        user_orders[user_id] = []
    user_orders[user_id].append(order_data)
    
    # Record order completion for activity tracking
    record_completed_order(user_id)
    
    # Clear cart and address state (list format)
    user_cart[user_id] = []
    # NOTE: Consolidated save_bot_data() call moved to end for performance
    if user_id in order_address_state:
        del order_address_state[user_id]
    
    # Send admin notification with delivery address

    # Get address for admin message (no Apple Maps link)
    address_text = address_info['address_text']
    
    # Strip coordinates from address for display
    display_address = strip_coordinates_from_address(address_text)
    
    # Escape markdown characters for safe formatting - but preserve ability to create links
    escaped_user_name = escape_markdown(user_name)
    # For addresses, only escape backticks if they already exist
    escaped_address_text = display_address.replace('`', '')  # Remove existing backticks, we'll add our own
    
    
    # Check if this is a conditional order
    conditional_warning = ""
    if order_data.get('is_conditional', False):
        conditional_warning = "⚠️ **CONDITIONAL ORDER** - Below minimum, fulfillment not guaranteed\n\n"
    
    admin_message = (
        f"🔔 **NEW ORDER RECEIVED** 🔔\n\n"
        f"{conditional_warning}"
        f"📦 **Order ID:** {order_id}\n"
        f"👤 **Customer:** [{escaped_user_name}](tg://user?id={user_id})\n"
        f"📍 **Region:** {user_region}\n"
        f"🏠 **Delivery Address:** {address_info['address_name']}\n"
        f"📋 **Copy Address:** `{escaped_address_text}`\n\n"
        f"🛒 **Items:**\n"
    )
    
    
    for item_data in cart:
        if isinstance(item_data, dict):
            item_name = item_data.get('name', 'Unknown Item')
            item_quantity = item_data.get('quantity', '1')
            item_price = item_data.get('price', 0)
            is_combo = item_data.get('is_combo', False)
            
            if is_combo:
                admin_message += f"• 🎉 {item_name} - {item_quantity} (${item_price:.2f})\n"
            else:
                admin_message += f"• {item_name} - {item_quantity} (${item_price:.2f})\n"
        else:
            admin_message += f"• {item_data}\n"
    
    # Add spin discount info to admin message if applicable
    if spin_discounts_applied:
        admin_message += f"\n💰 **Subtotal:** ${cart_breakdown['subtotal']:.2f}\n"
        for discount_line in spin_discounts_applied:
            admin_message += f"🎁 **Spin Reward:** -${discount_line['amount']:.2f}\n"
        admin_message += f"✨ **Final Total:** ${cart_breakdown['final_total']:.2f}\n"
    else:
        admin_message += f"\n💰 **Total:** ${total:.2f}\n"
    
    admin_message += f"⏰ **Time:** {timestamp}"
    
    # Quick action buttons for admin
    admin_buttons = [
        [InlineKeyboardButton("🚗 Alert Region - On the Way!", callback_data=f"alert_onway_{user_region}_{order_id}")],
        [InlineKeyboardButton("💬 Custom Region Alert", callback_data=f"alert_custom_{user_region}_{order_id}")],
        [InlineKeyboardButton("📋 Confirm", callback_data=f"confirm_order_{order_id}")],
        [InlineKeyboardButton("📶 Ping Multiple Regions", callback_data=f"ping_multiple_{order_id}")]
    ]
    
    # PERFORMANCE OPTIMIZATION: Send admin notifications in parallel instead of sequential loop
    async def send_admin_notification(admin_id):
        """Send notification to a single admin (for parallel execution)"""
        try:
            # Send location pin with actual address coordinates
            try:
                # Extract coordinates directly from address_text (format: "address|lat,lon")
                if '|' in address_text:
                    # Use embedded coordinates (exact location customer selected)
                    _, coords = address_text.split('|')
                    lat, lng = map(float, coords.split(','))
                    print(f"📍 Using embedded coordinates for map pin: {lat:.16f}, {lng:.16f}")
                else:
                    # Fallback to geocoding if no coordinates embedded
                    lat, lng = get_address_coordinates(address_text)
                    print(f"🗺️ Geocoded coordinates for map pin: {lat:.16f}, {lng:.16f}")
                
                await context.bot.send_location(
                    chat_id=admin_id,
                    latitude=lat,
                    longitude=lng,
                    live_period=None
                )
            except Exception as map_error:
                print(f"⚠️ Failed to send admin location pin to {admin_id}: {map_error}")
            
            # Send the detailed admin notification message
            await context.bot.send_message(
                chat_id=admin_id,
                text=admin_message,
                reply_markup=InlineKeyboardMarkup(admin_buttons),
                parse_mode="Markdown"
            )
        except Exception as e:
            print(f"⚠️ Failed to send admin notification to {admin_id}: {e}")
    
    # Send all admin notifications in parallel using asyncio.gather
    import asyncio
    await asyncio.gather(*[send_admin_notification(admin_id) for admin_id in ADMIN_USER_IDS], return_exceptions=True)
    
    # Check for mute preferences and apply auto-mute logic (default 24 hours for everyone)
    user_settings = user_reup_settings.get(user_id, {})
    mute_days = user_settings.get('mute_days', 1)  # Default to 1 day (24 hours) for all users
    mute_message = ""
    
    # Auto-mute all users after orders based on their preference (default 24 hours)
    mute_until = datetime.now() + timedelta(days=mute_days)
    user_notification_mutes[user_id] = mute_until
    # NOTE: Consolidated save_bot_data() call moved to end for performance
    
    mute_message = f"🔕 **Auto-muted for {mute_days} day{'s' if mute_days != 1 else ''}** until your next restock."
    print(f"🔕 Auto-muted user {user_id} for {mute_days} days (until {mute_until})")
    
    # Only show the "24 hours" message for users with default 1-day setting
    auto_pause_message = ""
    if mute_days == 1:
        auto_pause_message = "📱 We've automatically paused location updates for 24 hours.\n\n"
    
    # =================== SPIN WHEEL: Award spins based on order total ===================
    spins_earned = 0
    spin_reason = ""
    
    # Check if cart contains Quarter Pound product (🍔)
    has_qp = False
    for item_data in cart:
        if isinstance(item_data, dict):
            item_name = item_data.get('name', '')
            item_quantity = item_data.get('quantity', '')
            # Check if it's a QP (quarter pound) - look for 🍔 emoji or "qp" in quantity
            if '🍔' in item_name or '🍔' in str(item_quantity) or 'qp' in str(item_quantity).lower():
                has_qp = True
                break
    
    if has_qp:
        spins_earned = 5
        spin_reason = "QP purchase"
    elif total >= 100:
        spins_earned = 4
        spin_reason = "$100+ order"
    elif total >= 65:
        spins_earned = 3
        spin_reason = "$65+ order"
    elif total >= 40:
        spins_earned = 2
        spin_reason = "$40+ order"
    elif total >= 30:
        spins_earned = 1
        spin_reason = "$30+ order"
    
    spin_message = ""
    if spins_earned > 0:
        if award_spins(user_id, spins_earned, spin_reason):
            spin_message = f"🎰 **Bonus:** {spins_earned} spin{'s' if spins_earned > 1 else ''} earned! (when order is confirmed)\n"
            print(f"🎡 User {user_id} earned {spins_earned} spin(s) from {spin_reason} (${total:.2f})")
    
    # Customer confirmation with map image
    customer_address = address_info['address_text']
    # Strip coordinates for display
    display_customer_address = strip_coordinates_from_address(customer_address)
    
    # Build pricing section with spin discount breakdown
    pricing_section = ""
    if spin_discounts_applied:
        pricing_section = f"💰 **Subtotal:** ${cart_breakdown['subtotal']:.2f}\n"
        for discount_line in spin_discounts_applied:
            pricing_section += f"🎁 **Spin Reward:** -${discount_line['amount']:.2f}\n"
        pricing_section += f"✨ **Final Total:** ${cart_breakdown['final_total']:.2f}\n\n"
    else:
        pricing_section = f"💰 **Total:** ${total:.2f}\n\n"
    
    confirmation_text = (
        f"✅ **Order Placed Successfully!**\n\n"
        f"📦 **Order #**{order_id}\n"
        f"🏠 **Delivery:** {address_info['address_name']}\n"
        f"    `{display_customer_address}`\n"
        f"{pricing_section}"
        f"{spin_message}\n"
        f"📲 **You'll receive updates when:**\n"
        f"• Your order is being prepared\n"
        f"• We're on the way to you\n\n"
        f"{auto_pause_message}"
        f"{mute_message}\n\n"
        f"Thank you for choosing TTK! 🌿"
    )
    
    # Button logic: Always show notification settings access
    buttons = [
        [InlineKeyboardButton("🛍️ Continue", callback_data="browse_products")],
        [InlineKeyboardButton("📋 My Orders", callback_data="view_orders")],
        [InlineKeyboardButton("🔕 Mute Notifications", callback_data="order_mute_options")],
        [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
    ]
    
    # No map functionality needed for customer confirmations
    
    if is_callback:
        # Send the confirmation text only (no location pin)
        await update_or_query.edit_message_text(
            confirmation_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    else:
        # Send the confirmation text only (no location pin)
        await update_or_query.message.reply_text(
            confirmation_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    print(f"📦 Order {order_id} placed by user {user_id} for delivery to {address_info['address_text']}")
    
    # PERFORMANCE OPTIMIZATION: Single consolidated save at the end (cart clear + mute settings + order data)
    save_bot_data()
    
async def place_order_from_callback(query, context):
    """Handle order placement from button callback"""
    await query.answer()
    user_id = query.from_user.id
    cart = user_cart.get(user_id, [])
    
    if not cart:
        await query.edit_message_text("🛒 Your cart is empty.")
        return

    # Calculate total with error handling (list-based cart)
    total = 0.0
    failed_items = []
    
    for item_data in cart:
        if isinstance(item_data, dict):
            # New cart structure with detailed item data
            item_price = item_data.get('price', 0)
            is_combo = item_data.get('is_combo', False)
            item_name = item_data.get('name', 'Unknown Item')
            
            total += item_price
            print(f"💰 Callback pricing: {item_name} = ${item_price}")
            
        elif item_data.startswith("🎮 ") and ":" in item_data:
            # Combo handling (fallback for old data)
            try:
                combo_type_part = item_data.split(":")[0].replace("🎮 ", "")
                discount_amount = 10  # Fallback default
                
                products_part = item_data.split(": ")[1]
                individual_products = products_part.split(" + ")
                
                combo_total = 0
                for product_desc in individual_products:
                    if "(" in product_desc and ")" in product_desc:
                        product_name = product_desc.split(" (")[0].strip()
                        quantity_part = product_desc.split("(")[-1].replace(")", "").strip()
                        
                        for category, items in products_data.items():
                            for item in items:
                                if product_name in item['original_name']:
                                    price = get_canonical_price(item, quantity_part, category)
                                    if price:
                                        combo_total += price
                                        break
                            else:
                                continue
                            break
                
                if combo_total > 0:
                    discounted_price = max(1, int(combo_total - discount_amount))
                    total += discounted_price
                    print(f"💰 Callback combo pricing: {item_data} = ${discounted_price}")
                else:
                    failed_items.append(item_data)
                    
            except Exception as e:
                print(f"❌ Callback combo error for {item_data}: {e}")
                failed_items.append(item_data)
        else:
            # String format fallback
            print(f"❌ Callback: No price found for legacy item: {item_data}")
            failed_items.append(item_data)
    
    # Validate total and prevent $0.00 orders (same as finalize_order_with_address)
    if total <= 0 or failed_items:
        error_msg = f"❌ **Pricing Error - Cannot Place Order**\n\n"
        if total <= 0:
            error_msg += f"Order total is $0.00 - this indicates a pricing calculation error.\n\n"
        if failed_items:
            error_msg += f"**Failed to price these items:**\n"
            for item in failed_items:
                error_msg += f"• {item}\n"
            error_msg += f"\n"
        error_msg += f"Please remove these items and try again, or contact support."
        
        await query.edit_message_text(error_msg, parse_mode="Markdown")
        return
    
    # Generate order ID
    order_id = f"ORD{user_id}_{int(datetime.now().timestamp())}"
    
    # Get user info
    user = query.from_user
    username = user.username or "No username"
    first_name = user.first_name or "Unknown"
    
    user_orders[user_id] = {
        "order_id": order_id,
        "items": cart.copy(),
        "total": total,
        "time": datetime.now(),
        "status": "pending",
        "user_info": {
            "username": username,
            "first_name": first_name,
            "user_id": user_id
        }
    }
    
    # Create order summary for list-based cart
    order_summary_lines = []
    for item_data in cart:
        if isinstance(item_data, dict):
            item_name = item_data.get('name', 'Unknown Item')
            item_price = item_data.get('price', 0)
            item_quantity = item_data.get('quantity', '1')
            is_combo = item_data.get('is_combo', False)
            
            if is_combo:
                original_price = item_data.get('original_price', item_price)
                savings = item_data.get('savings', 0)
                order_summary_lines.append(f"- 🎉 {item_name} = ${item_price} (saved ${savings})")
            else:
                order_summary_lines.append(f"- {item_name} ({item_quantity}) = ${item_price}")
        else:
            # Legacy format fallback
            order_summary_lines.append(f"- {item_data}")
    
    order_summary = "\n".join(order_summary_lines)
    
    # Send confirmation to customer
    customer_message = (
        f"📦 *Order Confirmed!*\n\n"
        f"🏷️ Order ID: `{order_id}`\n\n"
        f"{order_summary}\n\n"
        f"💰 *Total: ${total:.2f}*\n\n"
        f"✅ Your order has been sent to our team\n"
        f"📞 We'll contact you to confirm details and delivery"
    )
    
    await query.edit_message_text(customer_message, parse_mode="Markdown")
    
    # Record order completion for activity tracking
    record_completed_order(user_id)
    
    # Clear the cart (as list, not dict)
    user_cart[user_id] = []
    save_bot_data()  # Save after clearing cart
    
    # Apply notification muting if user has reup settings configured
    reup_settings = user_reup_settings.get(user_id, {})
    mute_days = reup_settings.get('mute_days', 0)
    if mute_days > 0:
        mute_until = datetime.now() + timedelta(days=mute_days)
        user_notification_mutes[user_id] = mute_until
        print(f"🔕 User {user_id} notifications muted until {mute_until} ({mute_days} days)")
    
    # Notify admins with quick action buttons
    customer_region = user_regions.get(user_id, "Unknown")
    admin_message = (
        f"🚨 *NEW ORDER RECEIVED*\n\n"
        f"🏷️ Order ID: `{order_id}`\n"
        f"👤 Customer: {first_name} (@{username})\n"
        f"📍 Region: {customer_region}\n"
        f"🔢 User ID: `{user_id}`\n\n"
        f"🛒 *Order Details:*\n{order_summary}\n\n"
        f"💰 *Total: ${total:.2f}*\n\n"
        f"⏰ Ordered at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
    )
    
    # Create clean quick action buttons for drivers
    quick_buttons = []
    if customer_region != "Unknown":
        # Simplified message type buttons
        quick_buttons.append([InlineKeyboardButton(f"🚛 Might be heading to {customer_region}", callback_data=f"order_msg_{customer_region}_heading")])
        quick_buttons.append([InlineKeyboardButton(f"🚛 Mobile & in {customer_region}", callback_data=f"order_msg_{customer_region}_mobile_here")])
        quick_buttons.append([InlineKeyboardButton(f"🚛 Mobile & heading to {customer_region}", callback_data=f"order_msg_{customer_region}_mobile_coming")])
    
    # Add ping multiple regions and mark confirmed buttons
    quick_buttons.append([InlineKeyboardButton("📶 Ping Multiple Regions", callback_data="ping_multiple_regions")])
    quick_buttons.append([InlineKeyboardButton("✅ Mark as Confirmed", callback_data=f"confirm_order_{order_id}")])
    
    # Admin user IDs

    
    for admin_id in ADMIN_USER_IDS:
        try:
            await context.bot.send_message(
                chat_id=admin_id,
                text=admin_message,
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(quick_buttons) if quick_buttons else None
            )
            print(f"✅ Admin notification sent to {admin_id} for order {order_id}")
        except Exception as e:
            print(f"❌ Failed to send admin notification to {admin_id}: {e}")


# Search for products
async def create_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Explain the new product creation system"""
    user_id = update.effective_user.id
    
    # Check verification status first
    is_verified, verification_data, _ = check_verified_or_redirect(user_id)
    if not is_verified:
        message_text, keyboard = verification_data
        await update.message.reply_text(
            message_text,
            reply_markup=keyboard,
            parse_mode="Markdown"
        )
        return
    
    help_text = """
🎥 **Product Creation System**

**How to add products:**

1️⃣ **Send a photo or video** of your product to this bot
2️⃣ **Answer 5 simple questions:**
   • Product name
   • Category (🌿 Flower, 🛒 Carts, 🍄 Shrooms, 💊 Pills, 🧪 Syrup)
   • Star rating (⭐⭐⭐, ⭐⭐⭐⭐, ⭐⭐⭐⭐⭐)
   • Confirm or customize pricing
   • Done!

**📊 Preset Pricing:**
• **3-Star:** 8th: $20, 7th: $35, Half: $55, Ounce: $95, 2oz: $175, QP: $250
• **4-Star:** 8th: $30, 7th: $45, Half: $65, Ounce: $125, 2oz: $200, QP: $325  
• **5-Star:** 8th: $35, 7th: $55, Half: $75, Ounce: $145, 2oz: $225, QP: $400

**🎯 Features:**
• Video shows with products automatically
• Pricing displays on quantity buttons
• Smart categorization
• Professional shopping experience

**Ready? Just send a product photo or video to start!**
"""
    await update.message.reply_text(help_text, parse_mode="Markdown")

async def added_products_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show all products available in the bot (fallback + combos)"""
    user_id = update.message.from_user.id
    
    # Check verification status first
    is_verified, verification_data, _ = check_verified_or_redirect(user_id)
    if not is_verified:
        message_text, keyboard = verification_data
        await update.message.reply_text(
            message_text,
            reply_markup=keyboard,
            parse_mode="Markdown"
        )
        return
    
    # Get all available products using the new system
    products_data = get_products_for_user(user_id)
    
    if not products_data:
        await update.message.reply_text(
            "📦 *No Products Available*\n\n"
            "No products are currently available in the system.\n\n"
            "🎯 **Available Features:**\n"
            "• `/menu` → Browse available categories\n"
            "• `/search <item>` → Search for specific products",
            parse_mode="Markdown"
        )
        return
    
    # Count total products
    total_products = sum(len(items) for items in products_data.values())
    
    # Create display message
    message_parts = [f"📦 *Available Products* ({total_products} total)\n"]
    
    for category, items in products_data.items():
        message_parts.append(f"\n{category} ({len(items)} items)")
        
        for product in items[:5]:  # Show max 5 per category
            description = product.get('description', '⭐⭐⭐')
            price = product.get('price', '0')
            visible_status = "🔒" if not product.get('visible', True) else "👁️"
            combo_tag = " 🎉" if product.get('is_combo') else ""
            
            message_parts.append(
                f"  • {product['name']} {description}\n"
                f"    ${price} {visible_status}{combo_tag}"
            )
            
        if len(items) > 5:
            message_parts.append(f"    ... and {len(items) - 5} more")
    
    # Add management tips
    message_parts.extend([
        "\n🎯 **Quick Actions:**",
        "• `/menu` → Browse as customer",
        "• `/search <name>` → Find specific items", 
        "• 🔒 = Exclusive menu items",
        "• 🎉 = Combo deals"
    ])
    
    full_message = '\n'.join(message_parts)
    
    # Split message if too long (Telegram limit ~4000 chars)
    if len(full_message) > 3500:
        # Send first part
        first_part = '\n'.join(message_parts[:len(message_parts)//2])
        await update.message.reply_text(first_part, parse_mode="Markdown")
        
        # Send second part
        second_part = '\n'.join(message_parts[len(message_parts)//2:])
        await update.message.reply_text(second_part, parse_mode="Markdown")
    else:
        await update.message.reply_text(full_message, parse_mode="Markdown")

async def search_products(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    
    # Check verification status first
    is_verified, verification_data, _ = check_verified_or_redirect(user_id)
    if not is_verified:
        message_text, keyboard = verification_data
        await update.message.reply_text(
            message_text,
            reply_markup=keyboard,
            parse_mode="Markdown"
        )
        return
    
    query = ' '.join(context.args).lower()
    
    if not query:
        await update.message.reply_text("Please provide a search term.\nUsage: `/search <product name>`", parse_mode="Markdown")
        return

    # Get products accessible to this user
    products_data = get_products_for_user(user_id)
    matches = []
    
    for category, items in products_data.items():
        for item in items:
            if query in item['name'].lower() or query in item.get('original_name', '').lower():
                matches.append(item)
    
    if not matches:
        await update.message.reply_text(f"❌ No products found matching '{query}'.")
        return

    message = f"🔍 **Search Results for '{query}':**\n\n"
    for item in matches[:10]:  # Limit to 10 results
        price_info = f"${item['price']}" if item['price'] != "0" else "Price varies"
        if item.get('price_options'):
            price_info += " (multiple sizes)"
        
        message += f"**{item['original_name']}** - {price_info}\n"
        if item.get('short_description'):
            message += f"_{item['short_description']}_\n"
        message += "\n"
    
    if len(matches) > 10:
        message += f"... and {len(matches) - 10} more results\n\n"
    
    message += "Use /menu to browse and add items to your cart."
    await update.message.reply_text(message, parse_mode="Markdown")


# =================== Start Bot ===================
if __name__ == '__main__':
    # Get token from environment variable (try both common names)
    TOKEN = os.getenv('TELEGRAM_BOT_TOKEN') or os.getenv('BOT_TOKEN')
    if TOKEN:
        print(f"🔑 Token loaded: {TOKEN[:10]}...{TOKEN[-5:]}")
    else:
        print("❌ Error: Bot token not found!")
        print("Please set TELEGRAM_BOT_TOKEN or BOT_TOKEN in Replit secrets.")
        exit(1)
    
    # Start location webhook server in background thread
    webhook_thread = threading.Thread(target=run_webhook_server, daemon=True)
    webhook_thread.start()
    
    app = ApplicationBuilder().token(TOKEN).build()
    
    # Store global reference for webhook notifications in location module
    bot.location.bot_application = app

    
    # ========== Admin Menu Media Upload Handler ==========
    async def handle_admin_menu_media_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle photo, animation, or video uploads for menu media"""
        global menu_media
        user_id = update.message.from_user.id
        
        # Only process if admin is awaiting media upload
        if not context.user_data.get('awaiting_menu_media'):
            print(f"⚠️ Menu media handler called but awaiting_menu_media=False for user {user_id}")
            return
        
        print(f"🖼️ Processing menu media upload from user {user_id}")
            
        file_id = None
        media_type = None
        
        # Determine media type and extract file_id
        if update.message.photo:
            file_id = update.message.photo[-1].file_id  # Get highest resolution
            media_type = "photo"
            media_emoji = "📸"
        elif update.message.animation:
            file_id = update.message.animation.file_id
            media_type = "animation"  # GIFs
            media_emoji = "🎬"
        elif update.message.video:
            file_id = update.message.video.file_id
            media_type = "video"
            media_emoji = "🎥"
        else:
            # User sent text or unsupported media
            await update.message.reply_text(
                "❌ **Unsupported Media Type**\n\n"
                "Please send a photo, GIF, or video file.\n\n"
                "📸 **Supported:** JPG, PNG, GIF, MP4",
                parse_mode="Markdown"
            )
            return
        
        if file_id:
            # Store the media information
            from datetime import datetime
            menu_media = {
                'type': media_type,
                'file_id': file_id,
                'updated_by': user_id,
                'updated_at': datetime.now().isoformat()
            }
            
            # Clear the awaiting state
            context.user_data['awaiting_menu_media'] = False
            
            # Save data
            save_bot_data()
            
            # Send confirmation with action buttons
            buttons = [
                [InlineKeyboardButton("👀 Preview Menu", callback_data="admin_menu_preview")],
                [InlineKeyboardButton("🗑️ Remove Media", callback_data="admin_menu_remove_image")],
                [InlineKeyboardButton("🔙 Back to Panel", callback_data="admin_main")]
            ]
            
            await update.message.reply_text(
                f"✅ **Menu Media Updated!**\n\n"
                f"{media_emoji} **Type:** {media_type.title()}\n"
                f"🆔 **File ID:** `{file_id[:20]}...`\n"
                f"⏰ **Updated:** {datetime.now().strftime('%H:%M')}\n\n"
                f"Your menu will now display this {media_type} when customers use `/menu`.",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="Markdown"
            )

    # Video handler for testing - when users send videos directly to bot
    # ========== Product Creation Flow ==========
    async def handle_product_creation_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle photo or video uploads for product creation"""
        user_id = update.message.from_user.id
        file_id = None
        media_type = None
        
        if update.message.video:
            file_id = update.message.video.file_id
            media_type = "video"
            print(f"🎥 Product creation video received from user {user_id}")
        elif update.message.animation:
            file_id = update.message.animation.file_id
            media_type = "video"  # Treat animations as videos
            print(f"🎬 Product creation GIF/animation received from user {user_id}")
        elif update.message.photo:
            file_id = update.message.photo[-1].file_id  # Get highest resolution
            media_type = "photo"
            print(f"📸 Product creation photo received from user {user_id}")
        
        if file_id:
            # Clear any lingering notification state to prevent conflicts
            if user_id in admin_custom_notification_state:
                del admin_custom_notification_state[user_id]
                print(f"🧹 Cleared notification state for user {user_id} (starting product creation)")
            
            # Start product creation session
            product_creation_sessions[user_id] = {
                'step': 'name',
                'media_id': file_id,
                'media_type': media_type,
                'data': {}
            }
            
            media_emoji = "🎥" if media_type == "video" else "📸"
            await update.message.reply_text(
                f"{media_emoji} *Product {media_type.title()} Received!*\n\n"
                "Let's create your product step by step.\n\n"
                "**Step 1/6:** What is the product name?",
                parse_mode="Markdown"
            )
    
    async def handle_address_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle text input for address management"""
        user_id = update.message.from_user.id
        
        if user_id not in address_input_state:
            return  # Not in address input flow
        
        state = address_input_state[user_id]
        step = state['step']
        text = update.message.text.strip()
        
        if step == 'name':
            # Save address name
            state['temp_data']['name'] = text
            state['step'] = 'address'
            
            await update.message.reply_text(
                f"✅ **Address name:** {text}\n\n"
                f"📍 **Step 2:** Now enter the full address\n\n"
                f"Please add directional letters (N/S/E/W) and city if outside Philadelphia.\n"
                f"Example: `123 Main St, Philadelphia, PA`\n\n"
                f"💬 Type the address below:",
                parse_mode="Markdown"
            )
            
        elif step == 'address':
            # Save address and finalize
            state['temp_data']['address'] = text
            
            # Initialize user addresses if needed
            if user_id not in user_addresses:
                user_addresses[user_id] = []
            
            if state['editing_index'] is not None:
                # Editing existing address
                user_addresses[user_id][state['editing_index']] = state['temp_data']
                success_msg = f"✅ **Address Updated!**\n\n**{state['temp_data']['name']}**\n📍 {state['temp_data']['address']}"
            else:
                # Adding new address
                user_addresses[user_id].append(state['temp_data'])
                success_msg = f"✅ **Address Saved!**\n\n**{state['temp_data']['name']}**\n📍 {state['temp_data']['address']}\n\n🎉 This address is now available for orders!"
            
            save_bot_data()  # Save after address changes
            
            # Clear the input state
            del address_input_state[user_id]
            
            # Show success message with navigation
            buttons = [[InlineKeyboardButton("🏠 View All Addresses", callback_data="saved_addresses")],
                      [InlineKeyboardButton("🛒 Browse Products", callback_data="browse_products")],
                      [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]]
            
            await update.message.reply_text(
                success_msg,
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="Markdown"
            )
        
        elif step == 'order_address':
            # Handle address input for current order
            print(f"🟡 DEBUG: Processing order_address input: {text}")
            
            # Ensure address has coordinates embedded
            address_with_coords = ensure_address_has_coordinates(text)
            if not address_with_coords:
                address_with_coords = text  # Fallback to original if geocoding fails
            
            order_address_state[user_id] = {
                'address_name': 'Custom',
                'address_text': address_with_coords  # Store with coordinates
            }
            print(f"🟡 DEBUG: Set order_address_state for user {user_id}: {order_address_state[user_id]}")
            
            # Clear the input state
            del address_input_state[user_id]
            print(f"🟡 DEBUG: Cleared address_input_state for user {user_id}")
            
            # Check if user can save more addresses (max 2) - load on-demand
            user_address_list = get_user_addresses(user_id, user_addresses)
            can_save = len(user_address_list) < 2
            
            # Display clean address (without coordinates)
            display_address = strip_coordinates_from_address(address_with_coords)
            
            if can_save:
                # Show save prompt only if they have < 2 addresses
                buttons = [
                    [InlineKeyboardButton("💾 Save for Later", callback_data="save_order_address")],
                    [InlineKeyboardButton("⏭️ Just This Once", callback_data="confirm_order_address")]
                ]
                
                await update.message.reply_text(
                    f"✅ **Delivery Address Set!**\n\n"
                    f"📍 {display_address}\n\n"
                    f"💡 Save this address for faster checkout next time?",
                    reply_markup=InlineKeyboardMarkup(buttons),
                    parse_mode="Markdown"
                )
                print(f"💾 Offered to save address (user has {len(user_address_list)}/2 saved)")
            else:
                # User already has 2 addresses, just proceed
                buttons = [
                    [InlineKeyboardButton("📦 Place Order", callback_data="confirm_order_address")]
                ]
                
                await update.message.reply_text(
                    f"✅ **Delivery Address Set!**\n\n"
                    f"📍 {display_address}\n\n"
                    f"Ready to place your order!",
                    reply_markup=InlineKeyboardMarkup(buttons),
                    parse_mode="Markdown"
                )
                print(f"⏭️ Skipped save prompt (user already has 2/2 addresses)")
            
            print(f"🟡 DEBUG: Sent address buttons message to user {user_id}")

    async def handle_product_creation_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle text responses during product creation"""
        user_id = update.message.from_user.id
        
        # Address input is already handled by main handler, skip redundant call
        
        if user_id not in product_creation_sessions:
            return  # Not in creation flow
            
        session = product_creation_sessions[user_id]
        step = session['step']
        text = update.message.text.strip()
        
        if step == 'name':
            session['data']['name'] = text
            session['step'] = 'description'
            
            # Skip button for description
            skip_buttons = [
                [InlineKeyboardButton("⏭️ Skip Description", callback_data="skip_description")]
            ]
            
            await update.message.reply_text(
                f"✅ Product name: *{text}*\n\n"
                "**Step 2/6:** Enter a short description for this product (max 200 characters):\n\n"
                "💡 *Examples:*\n"
                "• `Premium quality indoor strain`\n"
                "• `Sweet fruity flavor profile`\n"
                "• `Potent hybrid for evening use`\n\n"
                "💬 Type your description below, or skip if not needed:",
                reply_markup=InlineKeyboardMarkup(skip_buttons),
                parse_mode="Markdown"
            )
            
        elif step == 'description':
            # Save description and move to category selection
            description = text[:200]  # Enforce 200 char limit
            session['data']['short_description'] = description
            session['step'] = 'category'
            
            # Category selection buttons
            category_buttons = [
                [InlineKeyboardButton("🌿 Flower", callback_data="create_cat_flower")],
                [InlineKeyboardButton("🖊️ Carts", callback_data="create_cat_carts")],
                [InlineKeyboardButton("🍄 Shrooms", callback_data="create_cat_shrooms")],
                [InlineKeyboardButton("💊 Pills", callback_data="create_cat_pills")],
                [InlineKeyboardButton("🧪 Syrup", callback_data="create_cat_syrup")],
                [InlineKeyboardButton("🚬 Pre-Rolls", callback_data="create_cat_prerolls")]
            ]
            
            await update.message.reply_text(
                f"✅ Description added: `{description}`\n\n"
                "**Step 3/6:** Select the product category:",
                reply_markup=InlineKeyboardMarkup(category_buttons),
                parse_mode="Markdown"
            )
            
        elif step == 'custom_price':
            # Handle custom price input
            if text.lower() == 'skip':
                # Skip custom pricing, use presets
                await finalize_product_creation(update, context, user_id)
                return
                
            try:
                # Parse custom prices (format: 8th:35,7th:55,half:95)
                custom_prices = {}
                if ':' in text:
                    price_pairs = text.split(',')
                    for pair in price_pairs:
                        if ':' in pair:
                            qty, price = pair.split(':', 1)
                            qty = qty.strip().lower()
                            price = int(price.strip().replace('$', ''))
                            custom_prices[qty] = price
                
                session['data']['custom_prices'] = custom_prices
                await finalize_product_creation(update, context, user_id)
                
            except Exception as e:
                await update.message.reply_text(
                    "❌ Invalid price format. Please use format: `8th:35,7th:55,half:95`\n\n"
                    "Or type 'skip' to keep preset prices.",
                    parse_mode="Markdown"
                )
    
    async def show_finalize_options(query, context, user_id):
        """Show finalize options: Finish Product or Limit Quantities"""
        session = product_creation_sessions[user_id]
        data = session['data']
        category = data['category']
        
        finalize_buttons = [
            [InlineKeyboardButton("✅ Finish Product", callback_data="create_finish")],
            [InlineKeyboardButton("⚙️ Limit Quantities (Optional)", callback_data="create_limit_qty")]
        ]
        
        await query.edit_message_text(
            f"**Step 6/6:** Product is ready to save!\n\n"
            f"📝 **{data['name']}**\n"
            f"📊 {category.title()}\n\n"
            f"You can finish now or optionally limit which quantities are available for this product.\n\n"
            f"💡 *Tip: Limit quantities if this product only has certain sizes available (e.g., 7ths and up only)*",
            reply_markup=InlineKeyboardMarkup(finalize_buttons),
            parse_mode="Markdown"
        )
    
    def extract_quantities_from_prices(prices, category):
        """Extract actual quantity keys and displays from product prices"""
        quantities = []
        seen_keys = set()
        
        if not prices or not isinstance(prices, list):
            return []
        
        # Normalize category: remove emojis and convert to lowercase
        category_normalized = category.lower().replace('🌿 ', '').replace('🛒 ', '').replace('🌳 ', '').replace('💊 ', '').replace('🧪 ', '').replace('🍄 ', '').strip()
        
        for price_line in prices:
            if not isinstance(price_line, str):
                continue
            
            qty_key = None
            qty_display = None
            
            if category_normalized == 'flower' or category_normalized == 'shrooms':
                if price_line.startswith('🧅🧅'):
                    qty_key, qty_display = '2oz', '🧅🧅 2 Ounces (56g)'
                elif price_line.startswith('🧅'):
                    qty_key, qty_display = 'ounce', '🧅 Ounce (28g)'
                elif price_line.startswith('🎱'):
                    qty_key, qty_display = '8th', '🎱 8th (3.5g)'
                elif price_line.startswith('🪙'):
                    qty_key, qty_display = '7th', '🪙 7th (7g)'
                elif price_line.startswith('🥝'):
                    qty_key, qty_display = 'half', '🥝 Half (14g)'
                elif price_line.startswith('🍔'):
                    qty_key, qty_display = 'qp', '🍔 QP'
                    
            elif category_normalized == 'carts':
                match = re.search(r'(\d+)\s*pc', price_line, re.I)
                if match:
                    count = match.group(1)
                    qty_key = f"{count}pc"
                    qty_display = f"{count} Cart{'s' if count != '1' else ''}"
                    
            elif category_normalized == 'prerolls' or category_normalized == 'pre-rolls':
                match = re.search(r'(\d+)\s*pc', price_line, re.I)
                if match:
                    count = match.group(1)
                    qty_key = count
                    qty_display = f"{count} Pre-Roll{'s' if count != '1' else ''}"
                    
            elif category_normalized == 'pills':
                match = re.search(r'(\d+)\s+pill', price_line, re.I)
                if match:
                    count = match.group(1)
                    qty_key = count
                    qty_display = f"{count} Pill{'s' if count != '1' else ''}"
                    
            elif category_normalized == 'syrup':
                if 'pint' in price_line.lower():
                    qty_key, qty_display = 'pint', 'Pint'
                else:
                    match = re.search(r'(\d+)\s*line', price_line, re.I)
                    if match:
                        count = match.group(1)
                        qty_key = f"{count}l"
                        qty_display = f"{count} Line{'s' if count != '1' else ''}"
            
            if qty_key and qty_key not in seen_keys:
                quantities.append((qty_key, qty_display))
                seen_keys.add(qty_key)
        
        return quantities
    
    async def show_quantity_limiter(query, context, user_id, mode='create', product_data=None, category_override=None, product_index_override=None):
        """Show quantity selection interface based on product type
        
        mode: 'create' for product creation, 'edit' for editing existing product
        """
        if mode == 'create':
            session = product_creation_sessions[user_id]
            category = session['data']['category']
            prices = session['data'].get('prices', [])
            
            # Initialize disabled_quantities if not exists
            if 'disabled_quantities' not in session['data']:
                session['data']['disabled_quantities'] = []
            
            disabled_quantities = session['data']['disabled_quantities']
        else:  # edit mode
            category = category_override
            prices = product_data.get('prices', [])
            disabled_quantities = product_data.get('disabled_quantities', [])
        
        # Extract actual quantities from product prices
        qty_options = extract_quantities_from_prices(prices, category)
        
        # Debug logging
        print(f"🔍 show_quantity_limiter DEBUG:")
        print(f"  - Category: {category}")
        print(f"  - Prices: {prices}")
        print(f"  - Extracted quantities: {qty_options}")
        
        if not qty_options:
            # Fallback to category defaults if no prices found (shouldn't happen in edit mode)
            if category == 'flower':
                qty_options = [
                    ("8th", "🎱 8th (3.5g)"),
                    ("7th", "🪙 7th (7g)"),
                    ("half", "🥝 Half (14g)"),
                    ("ounce", "🧅 Ounce (28g)"),
                    ("2oz", "🧅🧅 2 Ounces (56g)"),
                    ("qp", "🍔 QP")
                ]
            elif category == 'carts':
                qty_options = [
                    ("1pc", "1 Cart"),
                    ("2pc", "2 Carts"),
                    ("3pc", "3 Carts"),
                    ("4pc", "4 Carts"),
                    ("5pc", "5 Carts"),
                    ("10pc", "10 Carts"),
                    ("25pc", "25 Carts")
                ]
            elif category == 'prerolls':
                qty_options = [
                    ("1", "1 Pre-Roll"),
                    ("2", "2 Pre-Rolls"),
                    ("3", "3 Pre-Rolls"),
                    ("4", "4 Pre-Rolls"),
                    ("5", "5 Pre-Rolls"),
                    ("8", "8 Pre-Rolls")
                ]
            elif category == 'pills':
                qty_options = [
                    ("1", "1 Pill"),
                    ("2", "2 Pills"),
                    ("4", "4 Pills"),
                    ("5", "5 Pills")
                ]
            elif category == 'syrup':
                qty_options = [
                    ("1l", "1 Line"),
                    ("2l", "2 Lines"),
                    ("4l", "4 Lines"),
                    ("8l", "8 Lines"),
                    ("pint", "Pint")
                ]
            else:
                qty_options = [
                    ("1pc", "1pc"),
                    ("2pc", "2pc")
                ]
        
        # Create toggle buttons for each quantity
        buttons = []
        for key, display in qty_options:
            is_enabled = key not in disabled_quantities
            checkmark = "✅" if is_enabled else "❌"
            
            # Different callback based on mode
            if mode == 'create':
                callback = f"toggle_qty_{key}"
            else:  # edit mode
                callback = f"edit_toggle_qty_{category_override}_{product_index_override}_{key}"
            
            buttons.append([InlineKeyboardButton(
                f"{checkmark} {display}",
                callback_data=callback
            )])
        
        # Add done/cancel buttons based on mode
        if mode == 'create':
            buttons.append([
                InlineKeyboardButton("✅ Save & Finish Product", callback_data="create_finish"),
                InlineKeyboardButton("🔙 Back", callback_data="create_confirm_prices")
            ])
        else:  # edit mode
            buttons.append([
                InlineKeyboardButton("✅ Done", callback_data=f"edit_product_{category_override}_{product_index_override}")
            ])
        
        await query.edit_message_text(
            f"⚙️ **Limit Quantities**\n\n"
            f"Select which quantities to make available.\n"
            f"✅ = Available | ❌ = Hidden\n\n"
            f"Tap to toggle each option:",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    async def finalize_product_creation(update, context, user_id):
        """Finalize and save the created product"""
        session = product_creation_sessions[user_id]
        data = session['data']
        
        # Generate star rating text (for flower, cart, and preroll products)
        category = data['category']
        if category in ['flower', 'carts', 'prerolls']:
            stars = "⭐" * int(data['preset_key'])
        else:
            stars = ""  # No star rating for pills/syrup/shrooms
        
        # Use custom prices if provided, otherwise use preset
        if 'custom_prices' in data:
            # Create price list from custom prices
            prices = []
            custom = data['custom_prices']
            # Get preset prices based on category and preset_key from database
            category = data['category']
            preset_key = data['preset_key']
            pricing_templates = get_pricing_templates()
            if category == 'flower':
                preset = pricing_templates['flower'].get(int(preset_key), {})
                prices.append(f"🎱 ${custom.get('8th', preset.get('🎱', 35))} (3.5g)")
                prices.append(f"🪙 ${custom.get('7th', preset.get('🪙', 55))} (7g)")
                prices.append(f"🥝 ${custom.get('half', preset.get('🥝', 75))} (14g)")
                prices.append(f"🧅 ${custom.get('ounce', preset.get('🧅', 145))} (28g)")
                prices.append(f"🧅🧅 ${custom.get('2oz', preset.get('🧅🧅', 225))} (56g)")
                prices.append(f"🍔 ${custom.get('qp', preset.get('🍔', 400))} (QP)")
            elif category == 'carts':
                preset = pricing_templates['carts'].get(int(preset_key), {})
                prices.append(f"1pc ${custom.get('1pc', preset.get('1pc', 50))}")
                prices.append(f"2pc ${custom.get('2pc', preset.get('2pc', 95))}")
                prices.append(f"3pc ${custom.get('3pc', preset.get('3pc', 130))}")
                prices.append(f"4pc ${custom.get('4pc', preset.get('4pc', 165))}")
                prices.append(f"5pc ${custom.get('5pc', preset.get('5pc', 190))}")
                prices.append(f"10pc ${custom.get('10pc', preset.get('10pc', 295))}")
                prices.append(f"25pc ${custom.get('25pc', preset.get('25pc', 650))}")
            elif category == 'syrup':
                preset = pricing_templates['syrup'].get(preset_key, pricing_templates['syrup'].get('purple', {}))
                prices.append(f"1 line ${custom.get('1line', preset.get('1line', 100))}")
                prices.append(f"2 lines ${custom.get('2line', preset.get('2line', 160))}")
                prices.append(f"4 lines ${custom.get('4lines', preset.get('4lines', 300))}")
                prices.append(f"8 lines ${custom.get('8lines', preset.get('8lines', 600))}")
                prices.append(f"Pint ${custom.get('pint', preset.get('pint', 1100))}")
            elif category == 'pills':
                preset = pricing_templates['pills'].get('standard', {})
                prices.append(f"1 pill ${custom.get('1', preset.get('1', 15))}")
                prices.append(f"2 pills ${custom.get('2', preset.get('2', 25))}")
                prices.append(f"4 pills ${custom.get('4', preset.get('4', 40))}")
                prices.append(f"5 pills ${custom.get('5', preset.get('5', 45))}")
            elif category == 'prerolls':
                preset = pricing_templates['prerolls'].get(int(preset_key), {})
                prices.append(f"1pc ${custom.get('1', preset.get('1', 13))}")
                prices.append(f"2pc ${custom.get('2', preset.get('2', 22))}")
                prices.append(f"3pc ${custom.get('3', preset.get('3', 30))}")
                prices.append(f"4pc ${custom.get('4', preset.get('4', 40))}")
                prices.append(f"5pc ${custom.get('5', preset.get('5', 50))}")
                prices.append(f"8pc ${custom.get('8', preset.get('8', 70))}")
            else:
                preset = pricing_templates.get(category, {}).get(preset_key, {})
                # For other categories, use generic format
                for key, value in custom.items():
                    preset_value = preset.get(key, value)
                    prices.append(f"{key} ${value or preset_value}")
        else:
            # Use preset prices
            category = data['category']
            preset_key = data.get('preset_key', 'standard')
            prices = create_preset_prices_text(category, preset_key)
        
        # Create product with appropriate media
        photo_id = session['media_id'] if session['media_type'] == 'photo' else None
        video_id = session['media_id'] if session['media_type'] == 'video' else None
        
        new_product = {
            "name": data['name'],
            "original_name": data['name'],  # Add missing original_name field
            "grade": stars,
            "prices": prices,
            "visible": data['category'] not in ['pills', 'syrup'],  # Hide certain categories
            "photo": photo_id,
            "video": video_id,
            "short_description": data.get('short_description', '')[:200],  # New field for product descriptions (max 200 chars)
            "price_override": {},  # For custom per-product pricing
            "disabled": False,  # Ensure disabled field is set
            "disabled_quantities": data.get('disabled_quantities', [])  # Quantity limiting feature
        }
        
        # Add to fallback products in appropriate category using display name
        raw_category = data['category']
        category_display = {
            'flower': '🌿 Flower',
            'carts': '🖊️ Carts', 
            'shrooms': '🍄 Shrooms',
            'pills': '💊 Pills',
            'syrup': '🧪 Syrup',
            'prerolls': '🚬 Pre-Rolls'
        }
        
        # Use the proper display category name
        display_category = category_display.get(raw_category, raw_category)
        
        # Save product to database using helper function (loads fresh data first to prevent deleted products from reappearing)
        add_product_to_database(display_category, new_product)
        
        # Clean up session
        del product_creation_sessions[user_id]
        
        # Success message
        
        price_preview = '\n'.join(prices[:3])  # Show first 3 prices
        
        await update.message.reply_text(
            f"✅ *Product Created Successfully!*\n\n"
            f"📝 **{data['name']}**\n"
            f"📊 {display_category}\n"
            f"⭐ {stars}\n\n"
            f"💰 **Sample Prices:**\n{price_preview}\n\n"
            f"{'🎥 Video' if session['media_type'] == 'video' else '📸 Photo'} attached and ready!\n"
            f"📊 Product added to {display_category} category!",
            parse_mode="Markdown"
        )
    
    # Product creation callback handlers
    async def handle_skip_description(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle skip description during product creation"""
        query = update.callback_query
        if query is None:
            return
        
        await query.answer()
        user_id = query.from_user.id
        
        if user_id not in product_creation_sessions:
            return
            
        session = product_creation_sessions[user_id]
        # Skip description - set empty description and move to category
        session['data']['short_description'] = ''
        session['step'] = 'category'
        
        # Category selection buttons
        category_buttons = [
            [InlineKeyboardButton("🌿 Flower", callback_data="create_cat_flower")],
            [InlineKeyboardButton("🖊️ Carts", callback_data="create_cat_carts")],
            [InlineKeyboardButton("🍄 Shrooms", callback_data="create_cat_shrooms")],
            [InlineKeyboardButton("💊 Pills", callback_data="create_cat_pills")],
            [InlineKeyboardButton("🧪 Syrup", callback_data="create_cat_syrup")],
            [InlineKeyboardButton("🚬 Pre-Rolls", callback_data="create_cat_prerolls")]
        ]
        
        await query.edit_message_text(
            f"⏭️ **Description skipped**\n\n"
            "**Step 3/6:** Select the product category:",
            reply_markup=InlineKeyboardMarkup(category_buttons),
            parse_mode="Markdown"
        )
    
    async def handle_category_selection(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle category selection during product creation"""
        query = update.callback_query
        if query is None:
            return
        
        await query.answer()
        print(f"🍽️ CATEGORY HANDLER: Processing callback '{query.data}'")
        user_id = query.from_user.id
        
        if user_id not in product_creation_sessions:
            return
            
        session = product_creation_sessions[user_id]
        category = query.data.replace("create_cat_", "")
        session['data']['category'] = category
        session['step'] = 'star_rating'
        
        # Different pricing options based on category
        if category in ['flower', 'carts', 'pills', 'prerolls']:
            # Star rating buttons for flower, cart, pill, and preroll products
            preset_buttons = [
                [InlineKeyboardButton("⭐⭐ (2 stars)", callback_data=f"create_preset_{category}_2")],
                [InlineKeyboardButton("⭐⭐⭐ (3 stars)", callback_data=f"create_preset_{category}_3")],
                [InlineKeyboardButton("⭐⭐⭐⭐ (4 stars)", callback_data=f"create_preset_{category}_4")],
                [InlineKeyboardButton("⭐⭐⭐⭐⭐ (5 stars)", callback_data=f"create_preset_{category}_5")]
            ]
            prompt_text = "Select star rating (this determines preset pricing):"
        else:
            # Handle different categories - syrup has two options, shrooms has standard
            if category == 'syrup':
                preset_buttons = [
                    [InlineKeyboardButton("💜 Purple Syrup", callback_data=f"create_preset_{category}_purple")],
                    [InlineKeyboardButton("💚 Green Syrup", callback_data=f"create_preset_{category}_green")]
                ]
                prompt_text = "Select syrup type for preset pricing:"
            else:
                # Standard pricing for shrooms only
                preset_buttons = [
                    [InlineKeyboardButton("💰 Standard Pricing", callback_data=f"create_preset_{category}_standard")]
                ]
                category_names_simple = {
                    'shrooms': 'shroom'
                }
                prompt_text = f"Use standard pricing for {category_names_simple.get(category, category)} products:"
        
        category_names = {
            'flower': '🌿 Flower',
            'carts': '🖊️ Carts',
            'shrooms': '🍄 Shrooms', 
            'pills': '💊 Pills',
            'syrup': '🧪 Syrup',
            'prerolls': '🚬 Pre-Rolls'
        }
        
        await query.edit_message_text(
            f"✅ Category: *{category_names[category]}*\n\n"
            f"**Step 4/6:** {prompt_text}",
            reply_markup=InlineKeyboardMarkup(preset_buttons),
            parse_mode="Markdown"
        )
    
    async def handle_preset_selection(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle preset pricing selection and show preset prices"""
        query = update.callback_query
        if query is None:
            return
        
        await query.answer()
        print(f"⭐ PRESET HANDLER: Processing callback '{query.data}'")
        user_id = query.from_user.id
        
        if user_id not in product_creation_sessions:
            return
            
        session = product_creation_sessions[user_id]
        # Parse callback data: create_preset_category_key
        data_parts = query.data.replace("create_preset_", "").split("_")
        category = data_parts[0]
        preset_key = data_parts[1] if len(data_parts) > 1 else 'standard'
        
        session['data']['category'] = category
        session['data']['preset_key'] = preset_key
        session['step'] = 'price_confirmation'
        
        # Show preset prices
        preset_prices = create_preset_prices_text(category, preset_key)
        price_text = '\n'.join(preset_prices)
        
        confirm_buttons = [
            [InlineKeyboardButton("✅ Use These Prices", callback_data="create_confirm_prices")],
            [InlineKeyboardButton("✏️ Customize Prices", callback_data="create_custom_prices")]
        ]
        
        # Add back navigation for preset confirmation screen
        if category in ['flower', 'carts']:
            confirm_buttons.append([InlineKeyboardButton("🔙 Back to Star Rating", callback_data="preset_back_rating")])
        confirm_buttons.append([InlineKeyboardButton("⬅️ Back to Category", callback_data="preset_back_category")])
        
        # Create appropriate title based on category
        if category in ['flower', 'carts']:
            title = f"✅ Star Rating: {'⭐' * int(preset_key)}\n\n"
            subtitle = f"**Step 5/6:** Here are the preset prices for {preset_key}-star {category} products:\n\n"
        elif category == 'syrup':
            # Special handling for syrup purple/green selection
            syrup_type = "💜 Purple" if preset_key == "purple" else "💚 Green"
            title = f"✅ {syrup_type} Syrup Pricing\n\n"
            subtitle = f"**Step 5/6:** Here are the preset prices for {syrup_type.lower()} syrup:\n\n"
        elif category == 'prerolls':
            title = f"✅ Star Rating: {'⭐' * int(preset_key)}\n\n"
            subtitle = f"**Step 5/6:** Here are the standard prices for prerolls:\n\n"
        else:
            category_display = {
                'pills': '💊 Pills',
                'shrooms': '🍄 Shroom'
            }
            title = f"✅ {category_display.get(category, category.title())} Pricing\n\n"
            subtitle = f"**Step 5/6:** Here are the standard prices for {category}:\n\n"
        
        await query.edit_message_text(
            f"{title}"
            f"{subtitle}"
            f"💰 **Pricing:**\n{price_text}\n\n"
            "Do you want to use these prices or customize them?",
            reply_markup=InlineKeyboardMarkup(confirm_buttons),
            parse_mode="Markdown"
        )
    
    async def show_price_customization_menu(query, context, user_id, category, preset_key):
        """Show button-based price customization menu"""
        session = product_creation_sessions[user_id]
        
        # Get current prices (either custom or preset)
        if 'custom_prices' in session['data'] and session['data']['custom_prices']:
            current_prices = session['data']['custom_prices']
        else:
            current_prices = {}
            
        # Get preset prices for fallback from database
        pricing_templates = get_pricing_templates()
        if category == 'flower':
            preset_prices = pricing_templates['flower'].get(int(preset_key), {})
            price_items = [
                ("8th", "🎱", "3.5g"),
                ("7th", "🪙", "7g"), 
                ("half", "🥝", "14g"),
                ("ounce", "🧅", "28g"),
                ("2oz", "🧅🧅", "56g"),
                ("qp", "🍔", "QP")
            ]
        elif category == 'carts':
            preset_prices = pricing_templates['carts'].get(int(preset_key), {})
            price_items = [
                ("1pc", "1pc", ""),
                ("2pc", "2pc", ""),
                ("3pc", "3pc", ""),
                ("4pc", "4pc", ""),
                ("5pc", "5pc", ""),
                ("10pc", "10pc", ""),
                ("25pc", "25pc", "")
            ]
        elif category == 'prerolls':
            preset_prices = pricing_templates['prerolls'].get(int(preset_key), {})
            price_items = [
                ("1", "1pc", ""),
                ("2", "2pc", ""),
                ("3", "3pc", ""),
                ("4", "4pc", ""),
                ("5", "5pc", ""),
                ("8", "8pc", "")
            ]
        else:
            # For pills/syrup/shrooms - handle preset selection
            if category == 'syrup':
                # Syrup has purple/green presets
                preset_type = session.get('preset_key', 'purple')  # Default to purple
                preset_prices = pricing_templates[category].get(preset_type, {})
                price_items = [("1line", "1 line", ""), ("2line", "2 line", ""), ("4lines", "4 lines", ""), ("8lines", "8 lines", ""), ("pint", "Pint", "")]
            else:
                # Pills use star rating preset, shrooms use standard
                if category == 'pills':
                    preset_prices = pricing_templates[category].get(str(preset_key), {})
                    price_items = [("1", "1 pill", ""), ("2", "2 pills", ""), ("4", "4 pills", ""), ("5", "5 pills", "")]
                else:
                    preset_prices = pricing_templates[category].get('standard', {})
                    # Fallback for shrooms or any other category
                    price_items = [("1pc", "1pc", ""), ("2pc", "2pc", "")]
        
        # Create buttons for each price item
        buttons = []
        for key, display, unit in price_items:
            current_price = current_prices.get(key, preset_prices.get(key) if isinstance(preset_prices, dict) else preset_prices.get(display, 0))
            button_text = f"{display} ${current_price} {unit}".strip()
            buttons.append([InlineKeyboardButton(button_text, callback_data=f"editprice_{key}")])
        
        # Add navigation and action buttons
        buttons.append([
            InlineKeyboardButton("✅ Done Customizing", callback_data="customprice_done"),
            InlineKeyboardButton("🔄 Reset to Preset", callback_data="customprice_reset")
        ])
        buttons.append([
            InlineKeyboardButton("🔙 Back to Star Rating", callback_data="customprice_back_rating"),
            InlineKeyboardButton("⬅️ Back to Category", callback_data="customprice_back_category")
        ])
        
        await query.edit_message_text(
            f"💰 **Customize Prices**\n\n"
            f"Tap any price to edit it:\n\n"
            f"Current star rating: {'⭐' * int(preset_key) if category in ['flower', 'carts'] else 'Standard'}",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )

    async def handle_price_customization(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle price customization menu actions"""
        query = update.callback_query
        if query is None:
            return
        
        await query.answer()
        user_id = query.from_user.id
        
        if user_id not in product_creation_sessions:
            return
            
        session = product_creation_sessions[user_id]
        action = query.data.replace("customprice_", "")
        
        if action == "done":
            # Show finalize options (Finish Product or Limit Quantities)
            await show_finalize_options(query, context, user_id)
        elif action == "reset":
            # Reset to preset prices
            session['data']['custom_prices'] = {}
            category = session['data']['category']
            preset_key = session['data']['preset_key']
            await show_price_customization_menu(query, context, user_id, category, preset_key)
        elif action == "back_rating":
            # Go back to star rating selection
            session['step'] = 'star_rating'
            category = session['data']['category']
            
            # Show star rating options again
            if category in ['flower', 'carts', 'pills']:
                preset_buttons = [
                    [InlineKeyboardButton("⭐⭐ (2 stars)", callback_data=f"create_preset_{category}_2")],
                    [InlineKeyboardButton("⭐⭐⭐ (3 stars)", callback_data=f"create_preset_{category}_3")],
                    [InlineKeyboardButton("⭐⭐⭐⭐ (4 stars)", callback_data=f"create_preset_{category}_4")],
                    [InlineKeyboardButton("⭐⭐⭐⭐⭐ (5 stars)", callback_data=f"create_preset_{category}_5")]
                ]
                preset_buttons.append([InlineKeyboardButton("⬅️ Back to Category", callback_data="customprice_back_category")])
                
                category_names = {
                    'flower': '🌿 Flower',
                    'carts': '🖊️ Carts',
                    'pills': '💊 Pills'
                }
                
                await query.edit_message_text(
                    f"✅ Category: *{category_names[category]}*\n\n"
                    f"**Step 4/6:** Select star rating (this determines preset pricing):",
                    reply_markup=InlineKeyboardMarkup(preset_buttons),
                    parse_mode="Markdown"
                )
        elif action == "back_category":
            # Go back to category selection
            session['step'] = 'category'
            
            category_buttons = [
                [InlineKeyboardButton("🌿 Flower", callback_data="create_cat_flower")],
                [InlineKeyboardButton("🖊️ Carts", callback_data="create_cat_carts")],
                [InlineKeyboardButton("🍄 Shrooms", callback_data="create_cat_shrooms")],
                [InlineKeyboardButton("💊 Pills", callback_data="create_cat_pills")],
                [InlineKeyboardButton("🧪 Syrup", callback_data="create_cat_syrup")]
            ]
            
            await query.edit_message_text(
                f"✅ Product Name: *{session['data']['name']}*\n\n"
                "**Step 3/6:** Choose the product category:",
                reply_markup=InlineKeyboardMarkup(category_buttons),
                parse_mode="Markdown"
            )

    async def handle_price_edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle individual price item editing"""
        query = update.callback_query
        if query is None:
            return
        
        await query.answer()
        user_id = query.from_user.id
        
        if user_id not in product_creation_sessions:
            return
            
        session = product_creation_sessions[user_id]
        price_key = query.data.replace("editprice_", "")
        session['editing_price_key'] = price_key
        
        category = session['data']['category']
        preset_key = session['data']['preset_key']
        
        # Get current price
        if 'custom_prices' not in session['data']:
            session['data']['custom_prices'] = {}
            
        current_prices = session['data']['custom_prices']
        
        # Get preset price for this item
        pricing_templates = get_pricing_templates()
        if category == 'flower':
            preset_prices = pricing_templates['flower'].get(int(preset_key), {})
            preset_price = preset_prices.get(f"🎱" if price_key == "8th" else 
                                           f"🪙" if price_key == "7th" else
                                           f"🥝" if price_key == "half" else
                                           f"🧅" if price_key == "ounce" else
                                           f"🧅🧅" if price_key == "2oz" else
                                           f"🍔", 0)
        elif category == 'carts':
            preset_prices = pricing_templates['carts'].get(int(preset_key), {})
            preset_price = preset_prices.get(price_key, 0)
        elif category == 'syrup':
            # Syrup has purple/green presets - use safe fallback for invalid preset_key
            preset_prices = pricing_templates['syrup'].get(preset_key or 'purple', pricing_templates['syrup'].get('purple', {}))
            preset_price = preset_prices.get(price_key, 0)
        else:
            # Pills and shrooms use standard preset
            preset_prices = pricing_templates[category].get('standard', {})
            preset_price = preset_prices.get(price_key, 0)
            
        current_price = current_prices.get(price_key, preset_price)
        
        # Create price editing buttons - Type Price only
        buttons = [
            [InlineKeyboardButton(f"Current: ${current_price}", callback_data=f"pricechange_{price_key}_0")],
            [InlineKeyboardButton("💬 Type Price", callback_data=f"pricechange_type_{price_key}")],
            [InlineKeyboardButton("🔙 Menu", callback_data="pricechange_back")]
        ]
        
        price_display = {
            "8th": "🎱 8th (3.5g)",
            "7th": "🪙 7th (7g)", 
            "half": "🥝 Half (14g)",
            "ounce": "🧅 Ounce (28g)",
            "2oz": "🧅🧅 2oz (56g)",
            "qp": "🍔 QP",
            "1pc": "1 piece",
            "2pc": "2 pieces",
            "3pc": "3 pieces", 
            "4pc": "4 pieces",
            "5pc": "5 pieces",
            "10pc": "10 pieces",
            "25pc": "25 pieces"
        }
        
        display_name = price_display.get(price_key, price_key)
        
        await query.edit_message_text(
            f"💰 **Edit Price: {display_name}**\n\n"
            f"Current price: **${current_price}**\n"
            f"Preset price: ${preset_price}\n\n"
            f"Tap '💬 Type Price' to enter a custom amount\n"
            f"or tap 'Current' to reset to preset:",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )

    async def handle_price_change(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle price change button presses"""
        query = update.callback_query
        if query is None:
            return
        
        await query.answer()
        user_id = query.from_user.id
        
        if user_id not in product_creation_sessions:
            return
            
        session = product_creation_sessions[user_id]
        data_parts = query.data.replace("pricechange_", "").split("_", 1)  # Split into max 2 parts
        
        # Safety check: ensure we have valid callback data
        if len(data_parts) == 0 or not data_parts[0]:
            print(f"⚠️ Invalid price change callback: {query.data}")
            return
        
        if data_parts[0] == "back":
            # Go back to price customization menu
            category = session['data']['category']
            preset_key = session['data']['preset_key']
            await show_price_customization_menu(query, context, user_id, category, preset_key)
            return
        
        if data_parts[0] == "type":
            # Enable direct price typing mode
            if len(data_parts) < 2:
                print(f"⚠️ Truncated type callback (missing price_key): {query.data}")
                return  # Safety check
            price_key = data_parts[1]
            session['awaiting_price_input'] = price_key
            
            price_display = {
                "8th": "🎱 8th (3.5g)", "7th": "🪙 7th (7g)", "half": "🥝 Half (14g)",
                "ounce": "🧅 Ounce (28g)", "2oz": "🧅🧅 2oz (56g)", "qp": "🍔 QP",
                "1pc": "1 piece", "2pc": "2 pieces", "3pc": "3 pieces", "4pc": "4 pieces",
                "5pc": "5 pieces", "10pc": "10 pieces", "25pc": "25 pieces"
            }
            display_name = price_display.get(price_key, price_key)
            
            await query.edit_message_text(
                f"💬 **Type Price for {display_name}**\n\n"
                f"Simply type the price you want to set.\n\n"
                f"**Examples:**\n"
                f"• $40\n"
                f"• 40\n"
                f"• 35.50\n\n"
                f"Price must be between $1 and $500.\n\n"
                f"_Waiting for your input..._",
                parse_mode="Markdown"
            )
            return
        
        # Only remaining action is reset to preset (when clicking "Current: $X" button)
        if len(data_parts) < 2:
            print(f"⚠️ Truncated reset callback (missing change value): {query.data}")
            return  # Safety check
            
        price_key = data_parts[0]
        change_str = data_parts[1]
        
        if 'custom_prices' not in session['data']:
            session['data']['custom_prices'] = {}
            
        # Get current price
        category = session['data']['category']
        preset_key = session['data']['preset_key']
        
        pricing_templates = get_pricing_templates()
        if category == 'flower':
            preset_prices = pricing_templates['flower'].get(int(preset_key), {})
            preset_price = preset_prices.get(f"🎱" if price_key == "8th" else 
                                           f"🪙" if price_key == "7th" else
                                           f"🥝" if price_key == "half" else
                                           f"🧅" if price_key == "ounce" else
                                           f"🧅🧅" if price_key == "2oz" else
                                           f"🍔", 0)
        elif category == 'carts':
            preset_prices = pricing_templates['carts'].get(int(preset_key), {})
            preset_price = preset_prices.get(price_key, 0)
        elif category == 'syrup':
            # Syrup has purple/green presets - use safe fallback for invalid preset_key
            preset_prices = pricing_templates['syrup'].get(preset_key or 'purple', pricing_templates['syrup'].get('purple', {}))
            preset_price = preset_prices.get(price_key, 0)
        else:
            # Pills and shrooms use standard preset
            preset_prices = pricing_templates[category].get('standard', {})
            preset_price = preset_prices.get(price_key, 0)
            
        current_price = session['data']['custom_prices'].get(price_key, preset_price)
        
        # Handle reset to preset (only action now that increment/decrement is removed)
        if change_str == "0":
            # Reset to preset
            if price_key in session['data']['custom_prices']:
                del session['data']['custom_prices'][price_key]
            current_price = preset_price
        
        # Update the current price editing view
        price_display = {
            "8th": "🎱 8th (3.5g)",
            "7th": "🪙 7th (7g)", 
            "half": "🥝 Half (14g)",
            "ounce": "🧅 Ounce (28g)",
            "2oz": "🧅🧅 2oz (56g)",
            "qp": "🍔 QP",
            "1pc": "1 piece",
            "2pc": "2 pieces",
            "3pc": "3 pieces", 
            "4pc": "4 pieces",
            "5pc": "5 pieces",
            "10pc": "10 pieces",
            "25pc": "25 pieces"
        }
        
        display_name = price_display.get(price_key, price_key)
        
        # Create updated buttons - Type Price only
        buttons = [
            [InlineKeyboardButton(f"Current: ${current_price}", callback_data=f"pricechange_{price_key}_0")],
            [InlineKeyboardButton("💬 Type Price", callback_data=f"pricechange_type_{price_key}")],
            [InlineKeyboardButton("🔙 Menu", callback_data="pricechange_back")]
        ]
        
        await query.edit_message_text(
            f"💰 **Edit Price: {display_name}**\n\n"
            f"Current price: **${current_price}**\n"
            f"Preset price: ${preset_price}\n\n"
            f"Tap '💬 Type Price' to enter a custom amount\n"
            f"or tap 'Current' to reset to preset:",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )

    async def handle_direct_price_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle direct price input typed by user"""
        user_id = update.message.from_user.id
        price_text = update.message.text.strip()
        
        if user_id not in product_creation_sessions:
            return
        
        session = product_creation_sessions[user_id]
        price_key = session.get('awaiting_price_input')
        
        if not price_key:
            return
        
        category = session['data']['category']
        preset_key = session['data']['preset_key']
        
        # Parse price input - handle formats: "$40", "40", "35.50", "$35.50"
        try:
            # Remove dollar sign and any spaces
            clean_price = price_text.replace('$', '').replace(' ', '').strip()
            
            # Convert to float then int for whole dollar amounts
            price_value = float(clean_price)
            
            # Validate price range
            if price_value < 1:
                # Keep the flag set but show error
                await update.message.reply_text(
                    "❌ **Price Too Low**\n\n"
                    "Price must be at least $1.\n\n"
                    "Please try again or use /menu to cancel:",
                    parse_mode="Markdown"
                )
                return
            
            if price_value > 500:
                # Keep the flag set but show error
                await update.message.reply_text(
                    "❌ **Price Too High**\n\n"
                    "Price cannot exceed $500.\n\n"
                    "Please try again or use /menu to cancel:",
                    parse_mode="Markdown"
                )
                return
            
            # Convert to int if it's a whole number
            if price_value == int(price_value):
                price_value = int(price_value)
            
            # Set the price in session
            if 'custom_prices' not in session['data']:
                session['data']['custom_prices'] = {}
            
            session['data']['custom_prices'][price_key] = price_value
            
            # Get display name
            price_display = {
                "8th": "🎱 8th (3.5g)", "7th": "🪙 7th (7g)", "half": "🥝 Half (14g)",
                "ounce": "🧅 Ounce (28g)", "2oz": "🧅🧅 2oz (56g)", "qp": "🍔 QP",
                "1pc": "1 piece", "2pc": "2 pieces", "3pc": "3 pieces", "4pc": "4 pieces",
                "5pc": "5 pieces", "10pc": "10 pieces", "25pc": "25 pieces"
            }
            display_name = price_display.get(price_key, price_key)
            
            # Clear the awaiting flag BEFORE showing menu
            del session['awaiting_price_input']
            
            # Send confirmation and show price customization menu again
            await update.message.reply_text(
                f"✅ **Price Updated!**\n\n"
                f"{display_name}: **${price_value}**",
                parse_mode="Markdown"
            )
            
            # Return to price customization menu
            # Create a fake query object to reuse the menu function
            class FakeQuery:
                def __init__(self, message):
                    self.message = message
                    self.from_user = message.from_user
                    
                async def edit_message_text(self, text, **kwargs):
                    await self.message.reply_text(text, **kwargs)
            
            fake_query = FakeQuery(update.message)
            await show_price_customization_menu(fake_query, context, user_id, category, preset_key)
            
        except ValueError:
            # Keep the flag set but show error
            await update.message.reply_text(
                "❌ **Invalid Price Format**\n\n"
                "Please enter a valid price.\n\n"
                "**Examples:**\n"
                "• $40\n"
                "• 40\n"
                "• 35.50\n\n"
                "Please try again or use /menu to cancel:",
                parse_mode="Markdown"
            )

    async def handle_preset_navigation(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle navigation from preset confirmation screen"""
        query = update.callback_query
        if query is None:
            return
        
        await query.answer()
        user_id = query.from_user.id
        
        if user_id not in product_creation_sessions:
            return
            
        session = product_creation_sessions[user_id]
        action = query.data.replace("preset_back_", "")
        
        if action == "rating":
            # Go back to star rating selection
            session['step'] = 'star_rating'
            category = session['data']['category']
            
            # Show star rating options again
            if category in ['flower', 'carts']:
                preset_buttons = [
                    [InlineKeyboardButton("⭐⭐ (2 stars)", callback_data=f"create_preset_{category}_2")],
                    [InlineKeyboardButton("⭐⭐⭐ (3 stars)", callback_data=f"create_preset_{category}_3")],
                    [InlineKeyboardButton("⭐⭐⭐⭐ (4 stars)", callback_data=f"create_preset_{category}_4")],
                    [InlineKeyboardButton("⭐⭐⭐⭐⭐ (5 stars)", callback_data=f"create_preset_{category}_5")]
                ]
                preset_buttons.append([InlineKeyboardButton("⬅️ Back to Category", callback_data="preset_back_category")])
                
                category_names = {
                    'flower': '🌿 Flower',
                    'carts': '🖊️ Carts',
                }
                
                await query.edit_message_text(
                    f"✅ Category: *{category_names[category]}*\n\n"
                    f"**Step 4/6:** Select star rating (this determines preset pricing):",
                    reply_markup=InlineKeyboardMarkup(preset_buttons),
                    parse_mode="Markdown"
                )
        elif action == "category":
            # Go back to category selection
            session['step'] = 'category'
            
            category_buttons = [
                [InlineKeyboardButton("🌿 Flower", callback_data="create_cat_flower")],
                [InlineKeyboardButton("🖊️ Carts", callback_data="create_cat_carts")],
                [InlineKeyboardButton("🍄 Shrooms", callback_data="create_cat_shrooms")],
                [InlineKeyboardButton("💊 Pills", callback_data="create_cat_pills")],
                [InlineKeyboardButton("🧪 Syrup", callback_data="create_cat_syrup")]
            ]
            
            await query.edit_message_text(
                f"✅ Product Name: *{session['data']['name']}*\n\n"
                "**Step 3/6:** Choose the product category:",
                reply_markup=InlineKeyboardMarkup(category_buttons),
                parse_mode="Markdown"
            )

    async def handle_finalize_actions(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle final product creation actions"""
        query = update.callback_query
        if query is None:
            return
        
        await query.answer()
        user_id = query.from_user.id
        
        if user_id not in product_creation_sessions:
            return
        
        if query.data == "create_finish":
            # Actually finalize and save the product
            await finalize_product_creation(query, context, user_id)
        elif query.data == "create_limit_qty":
            # Show quantity limiter interface
            await show_quantity_limiter(query, context, user_id)
    
    async def handle_quantity_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle quantity toggle during product creation"""
        query = update.callback_query
        if query is None:
            return
        
        await query.answer()
        user_id = query.from_user.id
        
        if user_id not in product_creation_sessions:
            return
        
        session = product_creation_sessions[user_id]
        
        # Extract quantity key from callback data (toggle_qty_8th -> 8th)
        qty_key = query.data.replace("toggle_qty_", "")
        
        # Initialize disabled_quantities if not exists
        if 'disabled_quantities' not in session['data']:
            session['data']['disabled_quantities'] = []
        
        # Toggle the quantity
        if qty_key in session['data']['disabled_quantities']:
            session['data']['disabled_quantities'].remove(qty_key)
        else:
            session['data']['disabled_quantities'].append(qty_key)
        
        # Refresh the quantity limiter display
        await show_quantity_limiter(query, context, user_id)
    
    async def handle_price_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle price confirmation or customization request"""
        query = update.callback_query
        if query is None:
            return
        
        await query.answer()
        user_id = query.from_user.id
        
        if user_id not in product_creation_sessions:
            return
            
        session = product_creation_sessions[user_id]
        
        if query.data == "create_confirm_prices":
            # Show finalize options (Finish Product or Limit Quantities)
            await show_finalize_options(query, context, user_id)
            
        elif query.data == "create_custom_prices":
            # Show button-based price customization
            session['step'] = 'custom_price_buttons'
            category = session['data']['category']
            preset_key = session['data']['preset_key']
            
            # Initialize custom prices with preset values
            if 'custom_prices' not in session['data']:
                session['data']['custom_prices'] = {}
            
            await show_price_customization_menu(query, context, user_id, category, preset_key)
    
    # Combined media handler for both admin menu uploads and product creation
    async def handle_media_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Route media uploads to appropriate handler"""
        user_id = update.message.from_user.id
        
        # SECURITY: Only admins can upload media
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text(
                "❌ **Media Upload Restricted**\n\n"
                "Only administrators can upload media.\n\n"
                "Use the menu to browse available products.",
                parse_mode="Markdown"
            )
            return
        
        # Check if admin is uploading menu media (PRIORITY CHECK)
        if context.user_data.get('awaiting_menu_media'):
            print(f"📸 Routing to MENU upload handler for user {user_id}")
            await handle_admin_menu_media_input(update, context)
            return
            
        # Handle as product creation media (admin-only)
        print(f"📦 Routing to PRODUCT creation handler for user {user_id}")
        await handle_product_creation_media(update, context)
    
    # Add all handlers  
    app.add_handler(MessageHandler((filters.VIDEO | filters.PHOTO | filters.ANIMATION) & ~filters.UpdateType.CHANNEL_POST, handle_media_upload))
    app.add_handler(CallbackQueryHandler(handle_skip_description, pattern=r"^skip_description$"))
    app.add_handler(CallbackQueryHandler(handle_category_selection, pattern=r"^create_cat_"))
    app.add_handler(CallbackQueryHandler(handle_preset_selection, pattern=r"^create_preset_"))
    app.add_handler(CallbackQueryHandler(handle_price_confirmation, pattern=r"^create_(confirm|custom)_prices"))
    app.add_handler(CallbackQueryHandler(handle_finalize_actions, pattern=r"^create_(finish|limit_qty)"))
    app.add_handler(CallbackQueryHandler(handle_quantity_toggle, pattern=r"^toggle_qty_"))
    app.add_handler(CallbackQueryHandler(handle_price_customization, pattern=r"^customprice_"))
    app.add_handler(CallbackQueryHandler(handle_price_edit, pattern=r"^editprice_"))
    app.add_handler(CallbackQueryHandler(handle_price_change, pattern=r"^pricechange_"))
    app.add_handler(CallbackQueryHandler(handle_preset_navigation, pattern=r"^preset_back_"))
    
    # Bot commands
    app.add_handler(CommandHandler("start", start))
    # Region selection handlers - 2-step process
    app.add_handler(CallbackQueryHandler(handle_region_preview, pattern="^region_"))
    app.add_handler(CallbackQueryHandler(handle_region_confirmation, pattern="^confirm_region_"))
    app.add_handler(CallbackQueryHandler(handle_back_to_regions, pattern="^back_to_regions$"))
    app.add_handler(CommandHandler("menu", menu))
    app.add_handler(CommandHandler("search", search_products))
    app.add_handler(CommandHandler("create", create_command))
    app.add_handler(CommandHandler("added", added_products_command))
    
    # Add reup notification command for admins
    # =================== ADMIN PANEL SYSTEM ===================
    
    async def unverify_all_users_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Admin command to unverify all users"""
        user_id = update.effective_user.id
        
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text("❌ This command is for admins only.")
            return
            
        # Clear all verified users and blocked users
        user_count = len(verified_users)
        blocked_count = len(blocked_users)
        verified_users.clear()
        user_verification_data.clear()
        user_referral_rewards.clear()
        user_referral_codes.clear()
        referral_tracking.clear()
        blocked_users.clear()  # Also clear blocked users for fresh testing
        
        # Save data
        save_bot_data()
        
        await update.message.reply_text(
            f"✅ **All Users Reset**\n\n"
            f"🧹 Cleared {user_count} verified users\n"
            f"🚫 Cleared {blocked_count} blocked users\n"
            f"🔄 Reset all referral data\n"
            f"🎯 Ready for fresh testing\n\n"
            f"Users will need to verify again with referral codes.",
            parse_mode="Markdown"
        )
        
        print(f"🧪 ADMIN: Unverified all {user_count} users for testing")
    async def admin_panel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Main admin panel with button interface"""
        user_id = update.effective_user.id
    
        
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text("❌ This command is for admins only.")
            return
            
        # Create admin panel buttons
        sale_status = "🔥 ACTIVE" if is_sale_active else "💰 INACTIVE"
        fire_sale_button = "🛑 Stop Fire Sale" if is_sale_active else "🔥 Start Fire Sale"
        fire_sale_callback = "admin_stop_fire_sale" if is_sale_active else "admin_start_fire_sale"
        
        shop_status = "🟢 OPEN" if is_shop_open else "🔴 CLOSED"
        shop_button = "🔴 Close Shop" if is_shop_open else "🟢 Open Shop"
        shop_callback = "admin_close_shop" if is_shop_open else "admin_open_shop"
        
        gate_status = "🔓 UNLOCKED" if shop_unlocked else "🔒 LOCKED"
        gate_button = "🔒 Lock Gate" if shop_unlocked else "🔓 Unlock Gate"
        gate_callback = "admin_lock_gate" if shop_unlocked else "admin_unlock_gate"
        
        admin_buttons = [
            [InlineKeyboardButton("🗺️ Change Region", callback_data="admin_change_region")],
            [InlineKeyboardButton("📍 Check Current Region", callback_data="admin_check_region")],
            [InlineKeyboardButton(f"{shop_button} ({shop_status})", callback_data=shop_callback)],
            [InlineKeyboardButton("🔐 Security Gate Settings", callback_data="admin_security_gate_settings")],
            [InlineKeyboardButton(f"{fire_sale_button} ({sale_status})", callback_data=fire_sale_callback)],
            [InlineKeyboardButton("⚙️ Customize Fire Sale", callback_data="admin_customize_fire_sale")],
            [InlineKeyboardButton("🎉 Combo Manager", callback_data="admin_combo_manager")],
            [InlineKeyboardButton("📦 Product Manager", callback_data="admin_product_manager")],
            [InlineKeyboardButton("🎡 Spin Manager", callback_data="admin_spin_manager")],
            [InlineKeyboardButton("📏 Distance & Minimum Settings", callback_data="admin_distance_settings")],
            [InlineKeyboardButton("💳 Payment Methods", callback_data="admin_payment_methods")],
            [InlineKeyboardButton("📢 Send Notifications", callback_data="admin_send_notification")],
            [InlineKeyboardButton("📋 Main Menu Settings", callback_data="admin_main_menu_settings")],
            [InlineKeyboardButton("📊 Quick Stats", callback_data="admin_stats")],
            [InlineKeyboardButton("👥 View Members", callback_data="admin_view_members")],
            [InlineKeyboardButton("🏆 Referral Competition", callback_data="admin_competition")],
            [InlineKeyboardButton("⚠️ Expiring Customers", callback_data="admin_expiring")],
            [InlineKeyboardButton("🚫 View Blocked Users", callback_data="admin_view_blocked")],
            [InlineKeyboardButton("🧹 Unverify All Users", callback_data="admin_unverify_all")],
            [InlineKeyboardButton("❌ Close Panel", callback_data="admin_close")]
        ]
        
        # Owner-only button for admin management
        if user_id == OWNER_USER_ID:
            admin_buttons.insert(0, [InlineKeyboardButton("👥 Manage Admins", callback_data="admin_manage_admins")])
        
        await update.message.reply_text(
            f"🛠️ **ADMIN CONTROL PANEL** 🛠️\n\n"
            f"📍 **Current Serving:** {bot.location.current_serving_region}\n"
            f"🏪 **Shop Status:** {shop_status}\n"
            f"🚪 **Gate Status:** {gate_status}\n"
            f"🔥 **Fire Sale Status:** {sale_status}\n"
            f"👥 **Active Users:** {len(user_regions)} registered\n"
            f"🛒 **Active Carts:** {len([cart for cart in user_cart.values() if cart])}\n\n"
            f"**Quick Actions:**",
            reply_markup=InlineKeyboardMarkup(admin_buttons),
            parse_mode="Markdown"
        )

    # =================== MEMBER MANAGEMENT FUNCTIONS ===================
    def backfill_missing_user_data():
        """Backfill missing name and verification data for existing verified users"""
        for user_id in verified_users.copy():
            if user_id not in user_verification_data:
                # Create missing verification data entry
                user_verification_data[user_id] = {
                    'referred_by_code': 'Legacy_User',
                    'referred_by_user': None,
                    'join_date': '2025-09-23',  # Default date
                    'verification_method': 'legacy',
                    'first_name': f'Member_{str(user_id)[-4:]}',  # Use last 4 digits for readability
                    'last_name': '',
                    'username': ''
                }
            else:
                # Update existing entries that are missing name fields
                verification_data = user_verification_data[user_id]
                if 'first_name' not in verification_data:
                    verification_data['first_name'] = f'Member_{str(user_id)[-4:]}'
                if 'last_name' not in verification_data:
                    verification_data['last_name'] = ''
                if 'username' not in verification_data:
                    verification_data['username'] = ''
                if 'join_date' not in verification_data or verification_data['join_date'] == 'Unknown':
                    verification_data['join_date'] = '2025-09-23'
                if 'referred_by_code' not in verification_data or verification_data['referred_by_code'] == 'Unknown':
                    verification_data['referred_by_code'] = 'Legacy_User'
    
    def update_user_name_from_interaction(user_id, user_obj):
        """Update user name data when they interact with the bot"""
        if user_id in user_verification_data:
            verification_data = user_verification_data[user_id]
            # Only update if current data is placeholder
            if verification_data.get('first_name', '').startswith(('User_', 'Member_')) or not verification_data.get('first_name'):
                verification_data['first_name'] = user_obj.first_name or f'Member_{str(user_id)[-4:]}'
                verification_data['last_name'] = user_obj.last_name or ''
                verification_data['username'] = user_obj.username or ''
                save_bot_data()  # Save the updated data
    
    def get_members_page(page=0, per_page=6):
        """Get paginated member data for admin display"""
        # Get all verified users with their data
        members = []
        for user_id in verified_users:
            # Get verification data
            verification_data = user_verification_data.get(user_id, {})
            
            # Get rewards data
            rewards_data = user_referral_rewards.get(user_id, {})
            pending_rewards = len(rewards_data.get('pending_rewards', []))
            claimed_rewards = len(rewards_data.get('claimed_rewards', []))
            
            # Get referrer info
            referred_by_user = verification_data.get('referred_by_user')
            referred_by_code = verification_data.get('referred_by_code', 'Unknown')
            verification_method = verification_data.get('verification_method', 'Unknown')
            join_date = verification_data.get('join_date', 'Unknown')
            
            # Get name data
            first_name = verification_data.get('first_name', f'User_{user_id}')
            last_name = verification_data.get('last_name', '')
            username = verification_data.get('username', '')
            
            # Get activity tracking data
            total_orders = verification_data.get('total_orders', 0)
            days_inactive = get_days_since_last_order(user_id)
            activity_status = get_activity_status(user_id)
            
            members.append({
                'user_id': user_id,
                'join_date': join_date,
                'referred_by_code': referred_by_code,
                'referred_by_user': referred_by_user,
                'verification_method': verification_method,
                'pending_rewards': pending_rewards,
                'claimed_rewards': claimed_rewards,
                'first_name': first_name,
                'last_name': last_name,
                'username': username,
                'total_orders': total_orders,
                'days_inactive': days_inactive,
                'activity_status': activity_status
            })
        
        # Sort by join date (newest first)
        members.sort(key=lambda x: x['join_date'], reverse=True)
        
        # Paginate
        start_idx = page * per_page
        end_idx = start_idx + per_page
        page_members = members[start_idx:end_idx]
        
        total_pages = (len(members) + per_page - 1) // per_page
        
        return page_members, page, total_pages, len(members)

    async def handle_view_members(query, context, page=0):
        """Display paginated member list for admin"""
        # Backfill missing data for existing users first
        backfill_missing_user_data()
        save_bot_data()  # Save the backfilled data
        
        page_members, current_page, total_pages, total_members = get_members_page(page)
        
        if not page_members:
            await query.edit_message_text(
                "👥 **MEMBER MANAGEMENT**\n\n"
                "No verified members found.\n\n"
                "[🔙 Back to Admin Panel]",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_main")
                ]]),
                parse_mode="Markdown"
            )
            return
        
        # Build member display
        member_text = f"👥 **MEMBERS** (Page {current_page + 1}/{total_pages}) - {total_members} total\n\n"
        
        for member in page_members:
            user_id = member['user_id']
            join_date = member['join_date']
            referred_by_code = member['referred_by_code']
            referred_by_user = member['referred_by_user']
            verification_method = member['verification_method']
            pending_rewards = member['pending_rewards']
            claimed_rewards = member['claimed_rewards']
            first_name = member['first_name']
            last_name = member['last_name']
            username = member['username']
            total_orders = member['total_orders']
            days_inactive = member['days_inactive']
            activity_status = member['activity_status']
            
            # Build display name with Markdown escaping
            display_name = first_name.replace('*', '\\*').replace('_', '\\_').replace('`', '\\`')
            if last_name:
                last_name_escaped = last_name.replace('*', '\\*').replace('_', '\\_').replace('`', '\\`')
                display_name += f" {last_name_escaped}"
            if username:
                username_escaped = username.replace('*', '\\*').replace('_', '\\_').replace('`', '\\`')
                display_name += f" (@{username_escaped})"
                
            # Fallback to user ID if name is empty or default placeholder
            if not first_name or first_name.startswith('User_') or first_name.startswith('Member_'):
                display_name = f"User {user_id}"
            
            # Make name clickable with Telegram mention link
            clickable_name = f"[{display_name}](tg://user?id={user_id})"
                
            member_text += f"👤 {clickable_name}\n"
            member_text += f"├─ 🆔 ID: {user_id}\n"
            member_text += f"├─ 📅 Joined: {join_date}\n"
            
            # Add activity tracking information
            if total_orders == 0:
                member_text += f"├─ 📦 Last Order: Never\n"
            else:
                member_text += f"├─ 📦 Last Order: {days_inactive} days ago\n"
            
            member_text += f"├─ 🛒 Total Orders: {total_orders}\n"
            
            # Add status emoji
            if activity_status == 'active':
                status_display = "🟢 Active"
            elif activity_status == 'cooling':
                status_display = "🟡 Cooling"
            elif activity_status == 'at_risk':
                status_display = "🔴 At Risk"
            elif activity_status == 'never_ordered':
                status_display = "⚪ Never Ordered"
            else:  # 'new'
                status_display = "⚪ New"
            
            member_text += f"├─ 📊 Status: {status_display}\n"
            
            if verification_method == "admin":
                member_text += f"├─ 🎯 Admin Verification\n"
            elif verification_method == "open_gate":
                member_text += f"├─ 🔓 Open Gate (No Referral Required)\n"
            elif verification_method == "referral" and referred_by_user:
                # Get referrer name if available
                referrer_data = user_verification_data.get(referred_by_user, {})
                referrer_name = referrer_data.get('first_name', f'User {referred_by_user}')
                # Escape referrer name for Markdown
                referrer_name_escaped = referrer_name.replace('*', '\\*').replace('_', '\\_').replace('`', '\\`')
                member_text += f"├─ 🎯 Invited by: {referrer_name_escaped} (Code {referred_by_code})\n"
            else:
                member_text += f"├─ 🎯 Code: {referred_by_code}\n"
            
            member_text += f"├─ 🎁 Rewards: {pending_rewards} pending, {claimed_rewards} claimed\n"
            
            # Show member status (Banned, Kicked, or Active)
            if user_id in blocked_users:
                member_text += f"└─ 🚫 **BANNED**\n\n"
            elif user_id not in verified_users:
                member_text += f"└─ 👢 **KICKED** (Can Re-verify)\n\n"
            else:
                member_text += f"└─ ✅ Active Member\n\n"
        
        # Create navigation buttons
        nav_buttons = []
        
        # Previous/Next pagination
        page_nav = []
        if current_page > 0:
            page_nav.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"members_page_{current_page - 1}"))
        if current_page < total_pages - 1:
            page_nav.append(InlineKeyboardButton("➡️ Next", callback_data=f"members_page_{current_page + 1}"))
        
        if page_nav:
            nav_buttons.append(page_nav)
        
        # Action buttons - kick (temporary) or ban (permanent)
        nav_buttons.append([
            InlineKeyboardButton("👢 Kick User by ID", callback_data="admin_kick_by_id"),
            InlineKeyboardButton("🚫 Ban User by ID", callback_data="admin_ban_by_id")
        ])
        nav_buttons.append([
            InlineKeyboardButton("👁️ View Banned Members", callback_data="admin_view_blocked")
        ])
        
        # Back button
        nav_buttons.append([InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_main")])
        
        await query.edit_message_text(
            member_text,
            reply_markup=InlineKeyboardMarkup(nav_buttons),
            parse_mode="Markdown"
        )

    async def handle_kick_user(query, context, user_id):
        """Handle kicking a user (temporary removal - they can re-verify)"""
        # Remove from verified users but don't ban them
        if user_id in verified_users:
            verified_users.remove(user_id)
            
            # Mark kicked in verification data but keep their history
            if user_id in user_verification_data:
                user_verification_data[user_id]['kicked_date'] = datetime.now().strftime('%Y-%m-%d')
            
            # Update database directly to ensure persistence
            try:
                with get_db_connection() as conn:
                    if conn:
                        cursor = conn.cursor()
                        cursor.execute("""
                            UPDATE users 
                            SET is_verified = FALSE, updated_at = NOW() 
                            WHERE user_id = %s
                        """, (user_id,))
                        conn.commit()
                        print(f"✅ Database updated: User {user_id} set to is_verified=FALSE")
            except Exception as e:
                print(f"⚠️ Database update warning: {e}")
            
            # Save in-memory data
            save_bot_data()
            
            await query.answer(f"👢 User {user_id} has been kicked! They can re-verify with a valid code.")
            
            # Refresh the member list to show updated status
            await handle_view_members(query, context, page=0)
            
            print(f"👢 ADMIN: Kicked user {user_id} (can re-verify)")
        else:
            await query.answer(f"❌ User {user_id} is not currently verified!")

    async def handle_ban_user(query, context, user_id):
        """Handle banning a user (permanent block)"""
        # Ban the user permanently
        blocked_users.add(user_id)
        
        # If user was verified, unverify them
        if user_id in verified_users:
            verified_users.remove(user_id)
            # Mark banned in verification data
            if user_id in user_verification_data:
                user_verification_data[user_id]['banned_date'] = datetime.now().strftime('%Y-%m-%d')
        
        # Update database directly to ensure persistence
        try:
            with get_db_connection() as conn:
                if conn:
                    cursor = conn.cursor()
                    cursor.execute("""
                        UPDATE users 
                        SET is_blocked = TRUE, is_verified = FALSE, updated_at = NOW() 
                        WHERE user_id = %s
                    """, (user_id,))
                    conn.commit()
                    print(f"✅ Database updated: User {user_id} set to is_blocked=TRUE, is_verified=FALSE")
        except Exception as e:
            print(f"⚠️ Database update warning: {e}")
        
        # Save in-memory data
        save_bot_data()
        
        await query.answer(f"🚫 User {user_id} has been permanently banned!")
        
        # Refresh the member list to show updated status
        await handle_view_members(query, context, page=0)
        
        print(f"🚫 ADMIN: Banned user {user_id} (permanent)")

    async def handle_unban_user(query, context, user_id):
        """Handle unbanning a user"""
        # Remove ban
        if user_id in blocked_users:
            blocked_users.remove(user_id)
            
            # Remove banned date from verification data
            if user_id in user_verification_data and 'banned_date' in user_verification_data[user_id]:
                del user_verification_data[user_id]['banned_date']
            
            # Update database directly to ensure persistence
            try:
                with get_db_connection() as conn:
                    if conn:
                        cursor = conn.cursor()
                        cursor.execute("""
                            UPDATE users 
                            SET is_blocked = FALSE, updated_at = NOW() 
                            WHERE user_id = %s
                        """, (user_id,))
                        conn.commit()
                        print(f"✅ Database updated: User {user_id} set to is_blocked=FALSE")
            except Exception as e:
                print(f"⚠️ Database update warning: {e}")
            
            # Save in-memory data
            save_bot_data()
            
            await query.answer(f"✅ User {user_id} has been unbanned! They can now re-verify.")
            
            # Refresh the member list to show updated status
            await handle_view_members(query, context, page=0)
            
            print(f"✅ ADMIN: Unbanned user {user_id}")
        else:
            await query.answer("❌ User is not banned!")

    async def handle_expiring_customers(query, context):
        """Display at-risk and never-ordered customers for admin review"""
        # Backfill missing data first
        backfill_missing_user_data()
        save_bot_data()
        
        # Get all users with at-risk or never-ordered status
        expiring_users = []
        for user_id in verified_users:
            activity_status = get_activity_status(user_id)
            if activity_status in ['at_risk', 'never_ordered']:
                user_data = user_verification_data.get(user_id, {})
                days_inactive = get_days_since_last_order(user_id)
                total_orders = user_data.get('total_orders', 0)
                join_date = user_data.get('join_date', 'Unknown')
                first_name = user_data.get('first_name', f'User_{user_id}')
                last_name = user_data.get('last_name', '')
                username = user_data.get('username', '')
                
                expiring_users.append({
                    'user_id': user_id,
                    'days_inactive': days_inactive,
                    'total_orders': total_orders,
                    'join_date': join_date,
                    'activity_status': activity_status,
                    'first_name': first_name,
                    'last_name': last_name,
                    'username': username
                })
        
        # Sort by days inactive (highest first)
        expiring_users.sort(key=lambda x: x['days_inactive'], reverse=True)
        
        if not expiring_users:
            await query.edit_message_text(
                "⚠️ **EXPIRING CUSTOMERS**\n\n"
                "✅ No customers at risk!\n\n"
                "All verified customers are either active or in cooling period.\n\n"
                "[🔙 Back to Admin Panel]",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_main")
                ]]),
                parse_mode="Markdown"
            )
            return
        
        # Build expiring customers display (show first 3 with action buttons)
        expiring_text = f"⚠️ **EXPIRING CUSTOMERS** - {len(expiring_users)} at risk\n\n"
        
        buttons = []
        
        for i, user in enumerate(expiring_users[:3]):  # Show 3 users with buttons
            user_id = user['user_id']
            days_inactive = user['days_inactive']
            total_orders = user['total_orders']
            join_date = user['join_date']
            activity_status = user['activity_status']
            first_name = user['first_name']
            last_name = user['last_name']
            username = user['username']
            
            # Try to fetch fresh user data from Telegram if name is placeholder or missing
            if not first_name or first_name.startswith('User_') or first_name.startswith('Member_'):
                try:
                    chat = await context.bot.get_chat(user_id)
                    first_name = chat.first_name or f'User {user_id}'
                    last_name = chat.last_name or ''
                    username = chat.username or ''
                except Exception as e:
                    print(f"⚠️ Could not fetch user data for {user_id}: {e}")
                    first_name = f'User {user_id}'
                    last_name = ''
                    username = ''
            
            # Build display name
            display_name = first_name
            if last_name:
                display_name += f" {last_name}"
            if username:
                display_name += f" (@{username})"
            
            # Escape for Markdown
            display_name_escaped = display_name.replace('*', '\\*').replace('_', '\\_').replace('`', '\\`')
            
            # Status indicator
            if activity_status == 'at_risk':
                status_icon = "🔴"
                status_text = f"{days_inactive} days inactive"
            else:  # never_ordered
                status_icon = "⚪"
                status_text = f"Never ordered ({days_inactive} days since join)"
            
            expiring_text += f"{status_icon} [{display_name_escaped}](tg://user?id={user_id})\n"
            expiring_text += f"├─ 🆔 ID: {user_id}\n"
            expiring_text += f"├─ ⏰ {status_text}\n"
            expiring_text += f"├─ 🛒 Total Orders: {total_orders}\n"
            expiring_text += f"└─ 📅 Joined: {join_date}\n\n"
            
            # Add action buttons for this user
            buttons.append([
                InlineKeyboardButton(f"🚫 Kick {user_id}", callback_data=f"kick_inactive_{user_id}"),
                InlineKeyboardButton(f"⏰ Extend {user_id}", callback_data=f"extend_grace_{user_id}"),
                InlineKeyboardButton(f"⚠️ Warn {user_id}", callback_data=f"warn_inactive_{user_id}")
            ])
        
        if len(expiring_users) > 3:
            expiring_text += f"\n⚠️ Showing 3 of {len(expiring_users)} at-risk customers with action buttons\n"
            expiring_text += f"(Refresh to see different users)\n"
        
        # Add navigation buttons
        buttons.append([InlineKeyboardButton("🔄 Refresh List", callback_data="admin_expiring")])
        buttons.append([InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_main")])
        
        await query.edit_message_text(
            expiring_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    # =================== REFERRAL COMPETITION ADMIN HANDLERS ===================
    async def handle_admin_competition_dashboard(query, context):
        """Show admin dashboard for referral competition management"""
        await query.answer()
        
        # Get aggregate stats (unbounded COUNT and SUM) for accurate totals
        stats = get_competition_aggregate_stats()
        total_competitors = stats['total_competitors']
        total_invites = stats['total_invites']
        
        # Get current month/year
        from datetime import datetime
        now = datetime.now()
        current_month = now.strftime("%B %Y")
        
        # Get just the top competitor for display
        leaderboard_top = get_competition_leaderboard(limit=1)
        top_competitor = None
        if leaderboard_top and len(leaderboard_top) > 0:
            top = leaderboard_top[0]
            # Escape display name for Markdown to prevent injection
            top_display_escaped = top['display_name'].replace('*', '\\*').replace('_', '\\_').replace('`', '\\`')
            top_competitor = f"{top_display_escaped} ({top['monthly_invite_count']} invites)"
        
        message_text = (
            f"🏆 **REFERRAL COMPETITION ADMIN**\n\n"
            f"📅 **Current Period:** {current_month}\n"
            f"👥 **Total Competitors:** {total_competitors} enrolled\n"
            f"📈 **Total Invites This Month:** {total_invites}\n"
        )
        
        if top_competitor:
            message_text += f"🥇 **Current Leader:** {top_competitor}\n"
        
        message_text += "\n**Admin Actions:**"
        
        buttons = [
            [InlineKeyboardButton("📊 View All Competitors", callback_data="admin_comp_view_all")],
            [InlineKeyboardButton("🔄 Reset Monthly Counts", callback_data="admin_comp_reset_monthly")],
            [InlineKeyboardButton("🔗 View All Referral Tracking", callback_data="admin_comp_view_referrals")],
            [InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_main")]
        ]
        
        await query.edit_message_text(
            message_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    async def handle_admin_view_all_competitors(query, context):
        """View all enrolled competitors with their stats"""
        await query.answer()
        
        # Get all competitors
        leaderboard = get_competition_leaderboard(limit=100)
        
        if not leaderboard:
            await query.edit_message_text(
                "🏆 **ALL COMPETITORS**\n\n"
                "No competitors enrolled yet.\n\n"
                "Users can enroll via the Referrals tab in the main menu.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🔙 Back", callback_data="admin_competition")
                ]]),
                parse_mode="Markdown"
            )
            return
        
        # Build competitor list
        message_text = f"🏆 **ALL COMPETITORS** - {len(leaderboard)} Total\n\n"
        
        for i, comp in enumerate(leaderboard, 1):
            user_id = comp['user_id']
            display_name = comp['display_name']
            monthly_count = comp['monthly_invite_count']
            total_lifetime = comp.get('total_invites_all_time', 0)
            enrolled_date = comp.get('enrolled_date', 'Unknown')
            
            # Medal for top 3
            if i == 1:
                medal = "🥇"
            elif i == 2:
                medal = "🥈"
            elif i == 3:
                medal = "🥉"
            else:
                medal = f"{i}."
            
            # Escape display name for Markdown
            display_name_escaped = display_name.replace('*', '\\*').replace('_', '\\_').replace('`', '\\`')
            
            message_text += f"{medal} [{display_name_escaped}](tg://user?id={user_id})\n"
            message_text += f"├─ 📊 Monthly: {monthly_count} invites\n"
            message_text += f"├─ 🎯 Lifetime: {total_lifetime} invites\n"
            message_text += f"└─ 📅 Enrolled: {enrolled_date}\n\n"
        
        buttons = [
            [InlineKeyboardButton("🔙 Back to Competition", callback_data="admin_competition")]
        ]
        
        await query.edit_message_text(
            message_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    async def handle_admin_reset_monthly_counts(query, context):
        """Show confirmation dialog for monthly reset"""
        await query.answer()
        
        from datetime import datetime
        current_month = datetime.now().strftime("%B %Y")
        
        message_text = (
            f"🔄 **RESET MONTHLY COUNTS**\n\n"
            f"⚠️ **WARNING:** This will reset all monthly invite counts to 0 for all competitors.\n\n"
            f"📅 **Current Period:** {current_month}\n\n"
            f"This action should be performed:\n"
            f"• At the end of each month\n"
            f"• After declaring the monthly winner\n\n"
            f"**Are you sure you want to reset all monthly counts?**"
        )
        
        buttons = [
            [InlineKeyboardButton("✅ Yes, Reset Monthly Counts", callback_data="admin_comp_reset_confirm")],
            [InlineKeyboardButton("❌ Cancel", callback_data="admin_competition")]
        ]
        
        await query.edit_message_text(
            message_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    async def handle_admin_confirm_reset(query, context):
        """Actually perform the monthly count reset"""
        await query.answer()
        
        # Reset monthly counts in database
        try:
            from datetime import datetime
            conn = get_connection()
            with conn.cursor() as cur:
                # Update all competitors - reset monthly count and update last_reset fields
                cur.execute("""
                    UPDATE referral_competitions 
                    SET monthly_invite_count = 0,
                        last_reset_month = %s,
                        last_reset_year = %s
                    WHERE user_id IS NOT NULL
                """, (datetime.now().month, datetime.now().year))
                
                reset_count = cur.rowcount
                conn.commit()
            return_connection(conn)
            
            current_month = datetime.now().strftime("%B %Y")
            
            message_text = (
                f"✅ **MONTHLY COUNTS RESET**\n\n"
                f"Successfully reset monthly invite counts for {reset_count} competitors.\n\n"
                f"📅 **New Period Started:** {current_month}\n\n"
                f"All competitors now start from 0 invites this month."
            )
            
            buttons = [
                [InlineKeyboardButton("📊 View Competitors", callback_data="admin_comp_view_all")],
                [InlineKeyboardButton("🔙 Back to Competition", callback_data="admin_competition")]
            ]
            
            await query.edit_message_text(
                message_text,
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="Markdown"
            )
            
            print(f"🔄 ADMIN: Reset monthly counts for {reset_count} competitors")
            
        except Exception as e:
            await query.edit_message_text(
                f"❌ **ERROR**\n\n"
                f"Failed to reset monthly counts: {str(e)}\n\n"
                f"Please try again or contact developer.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🔙 Back", callback_data="admin_competition")
                ]]),
                parse_mode="Markdown"
            )
            print(f"❌ Error resetting monthly counts: {e}")
    
    async def handle_admin_view_referral_tracking(query, context):
        """View all referral tracking data - who referred whom"""
        await query.answer()
        
        # Build referral tracking display
        if not referral_tracking or len(referral_tracking) == 0:
            message_text = "🔗 **REFERRAL TRACKING**\n\nNo referrals tracked yet."
        else:
            message_text = f"🔗 **REFERRAL TRACKING** - {len(referral_tracking)} Referrers\n\n"
            
            # Sort by number of referrals (highest first)
            sorted_referrers = sorted(
                referral_tracking.items(),
                key=lambda x: len(x[1]),
                reverse=True
            )
            
            for referrer_id, referred_users in sorted_referrers[:20]:  # Show top 20
                # Get referrer info
                ref_data = user_verification_data.get(referrer_id, {})
                ref_first = ref_data.get('first_name', f'User {referrer_id}')
                ref_last = ref_data.get('last_name', '')
                ref_username = ref_data.get('username', '')
                
                referrer_name = ref_first
                if ref_last:
                    referrer_name += f" {ref_last}"
                if ref_username:
                    referrer_name += f" (@{ref_username})"
                
                # Escape for Markdown
                referrer_name_escaped = referrer_name.replace('*', '\\*').replace('_', '\\_').replace('`', '\\`')
                
                message_text += f"📤 [{referrer_name_escaped}](tg://user?id={referrer_id})\n"
                message_text += f"└─ Referred {len(referred_users)} users: "
                
                # Show first 3 referred user IDs
                referred_preview = [str(uid) for uid in referred_users[:3]]
                if len(referred_users) > 3:
                    referred_preview.append(f"...+{len(referred_users) - 3} more")
                
                message_text += ", ".join(referred_preview) + "\n\n"
            
            if len(referral_tracking) > 20:
                message_text += f"\n📊 Showing top 20 of {len(referral_tracking)} referrers\n"
        
        buttons = [
            [InlineKeyboardButton("🔙 Back to Competition", callback_data="admin_competition")]
        ]
        
        await query.edit_message_text(
            message_text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
    
    async def handle_kick_inactive_user(query, context):
        """Handle kicking an inactive user"""
        user_id_to_kick = int(query.data.replace("kick_inactive_", ""))
        admin_id = query.from_user.id
        
        # Check admin authorization
        if admin_id not in ADMIN_USER_IDS:
            await query.answer("❌ Admin only action!")
            return
        
        # Unverify the user (kick them)
        if user_id_to_kick in verified_users:
            verified_users.remove(user_id_to_kick)
            
            # Update verification data to mark as kicked
            if user_id_to_kick in user_verification_data:
                user_verification_data[user_id_to_kick]['kicked_date'] = datetime.now().strftime('%Y-%m-%d')
                user_verification_data[user_id_to_kick]['kicked_reason'] = 'inactive'
            
            # Save data
            save_bot_data()
            
            # Send notification to user
            try:
                await context.bot.send_message(
                    chat_id=user_id_to_kick,
                    text=(
                        "⚠️ **Account Access Removed**\n\n"
                        "Your access to TTK Menu Bot has been removed due to inactivity.\n\n"
                        "If you'd like to regain access, please contact an admin for a new referral code.\n\n"
                        "Thank you for being part of our community!"
                    ),
                    parse_mode="Markdown"
                )
            except Exception as e:
                print(f"⚠️ Failed to notify kicked user {user_id_to_kick}: {e}")
            
            await query.answer(f"✅ User {user_id_to_kick} has been kicked for inactivity!")
            print(f"🚫 ADMIN: Kicked inactive user {user_id_to_kick}")
        else:
            await query.answer("❌ User not found or already removed!")
        
        # Refresh the expiring customers panel
        await handle_expiring_customers(query, context)
    
    async def handle_extend_grace_period(query, context):
        """Handle extending grace period for a user"""
        user_id_to_extend = int(query.data.replace("extend_grace_", ""))
        admin_id = query.from_user.id
        
        # Check admin authorization
        if admin_id not in ADMIN_USER_IDS:
            await query.answer("❌ Admin only action!")
            return
        
        # Extend grace period by 7 days
        if user_id_to_extend in user_verification_data:
            grace_until = datetime.now() + timedelta(days=7)
            user_verification_data[user_id_to_extend]['grace_period_extended_until'] = grace_until.isoformat()
            
            # Save data
            save_bot_data()
            
            # Send notification to user
            try:
                await context.bot.send_message(
                    chat_id=user_id_to_extend,
                    text=(
                        "✅ **Grace Period Extended**\n\n"
                        "Good news! You've been granted a 7-day grace period to place an order.\n\n"
                        "📅 Your grace period expires: " + grace_until.strftime('%Y-%m-%d') + "\n\n"
                        "🛒 Check /menu to browse our products and place an order!\n\n"
                        "Thank you for staying with TTK!"
                    ),
                    parse_mode="Markdown"
                )
            except Exception as e:
                print(f"⚠️ Failed to notify user {user_id_to_extend} about grace extension: {e}")
            
            await query.answer(f"✅ Extended grace period for user {user_id_to_extend} by 7 days!")
            print(f"⏰ ADMIN: Extended grace period for user {user_id_to_extend} until {grace_until}")
        else:
            await query.answer("❌ User not found!")
        
        # Refresh the expiring customers panel
        await handle_expiring_customers(query, context)
    
    async def handle_warn_inactive_user(query, context):
        """Handle sending warning to an inactive user"""
        user_id_to_warn = int(query.data.replace("warn_inactive_", ""))
        admin_id = query.from_user.id
        
        # Check admin authorization
        if admin_id not in ADMIN_USER_IDS:
            await query.answer("❌ Admin only action!")
            return
        
        # Get user data for personalized warning
        user_data = user_verification_data.get(user_id_to_warn, {})
        total_orders = user_data.get('total_orders', 0)
        days_inactive = get_days_since_last_order(user_id_to_warn)
        
        # Build warning message
        if total_orders == 0:
            warning_message = (
                "⚠️ **Activity Warning**\n\n"
                f"Hi! We noticed you haven't placed an order yet (joined {days_inactive} days ago).\n\n"
                "We'd love to serve you! Check out our menu and place your first order soon.\n\n"
                "🛒 Use /menu to browse our products!\n\n"
                "If you have any questions or concerns, feel free to reach out to our team."
            )
        else:
            warning_message = (
                "⚠️ **We Miss You!**\n\n"
                f"It's been {days_inactive} days since your last order, and we'd love to see you back!\n\n"
                f"You've made {total_orders} order{'s' if total_orders > 1 else ''} with us - thank you for your support!\n\n"
                "🛒 Check /menu to see what's new and place an order soon.\n\n"
                "We appreciate your business and hope to serve you again soon!"
            )
        
        # Send warning to user
        try:
            await context.bot.send_message(
                chat_id=user_id_to_warn,
                text=warning_message,
                parse_mode="Markdown"
            )
            await query.answer(f"✅ Sent warning to user {user_id_to_warn}!")
            print(f"⚠️ ADMIN: Sent inactivity warning to user {user_id_to_warn}")
        except Exception as e:
            await query.answer(f"❌ Failed to send warning: {str(e)}")
            print(f"❌ Failed to send warning to user {user_id_to_warn}: {e}")
        
        # Refresh the expiring customers panel
        await handle_expiring_customers(query, context)

    async def handle_view_blocked_users(query, context):
        """Display banned users list for admin"""
        if not blocked_users:
            await query.edit_message_text(
                "🚫 **BANNED MEMBERS MANAGEMENT**\n\n"
                "No banned users found.\n\n"
                "All users currently have access to the bot.\n\n"
                "[🔙 Back to Admin Panel]",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_main")
                ]]),
                parse_mode="Markdown"
            )
            return

        # Build banned users display
        blocked_text = f"🚫 **BANNED MEMBERS** - {len(blocked_users)} total\n\n"
        
        for user_id in blocked_users:
            # Get user data if available
            if user_id in user_verification_data:
                user_data = user_verification_data[user_id]
                first_name = user_data.get('first_name', f'User_{user_id}')
                last_name = user_data.get('last_name', '')
                username = user_data.get('username', '')
                join_date = user_data.get('join_date', 'Unknown')
                blocked_date = user_data.get('blocked_date', 'Unknown')
                
                # Build display name - prioritize username over ID
                if username:
                    # Show username if available
                    username_escaped = username.replace('*', '\\*').replace('_', '\\_').replace('`', '\\`')
                    display_name = f"@{username_escaped}"
                elif first_name and not first_name.startswith(f'User_{user_id}'):
                    # Show real first/last name if available (not placeholder)
                    display_name = first_name.replace('*', '\\*').replace('_', '\\_').replace('`', '\\`')
                    if last_name:
                        last_name_escaped = last_name.replace('*', '\\*').replace('_', '\\_').replace('`', '\\`')
                        display_name += f" {last_name_escaped}"
                else:
                    # No username or real name, show placeholder
                    display_name = "No display name"
            else:
                # No data available
                display_name = "No display name"
                join_date = "Unknown"
                blocked_date = "Unknown"
                
            blocked_text += f"🚫 **[{display_name}](tg://user?id={user_id})**\n"
            blocked_text += f"├─ 🆔 ID: {user_id}\n"
            blocked_text += f"├─ 📅 Joined: {join_date}\n"
            blocked_text += f"└─ 🚫 Banned: {blocked_date}\n\n"

        # Create unban buttons for banned users (limit to 10 for UI cleanliness)
        nav_buttons = []
        unban_buttons = []
        
        blocked_list = list(blocked_users)[:10]  # Limit to first 10 for UI
        for i, user_id in enumerate(blocked_list):
            # Get display name for button
            if user_id in user_verification_data:
                button_name = user_verification_data[user_id].get('first_name', f'User_{user_id}')
            else:
                button_name = f"User_{user_id}"
                
            if len(button_name) > 10:  # Truncate long names for button display
                button_name = button_name[:8] + "..."
                
            unban_buttons.append(InlineKeyboardButton(
                f"✅ Unban {button_name}", 
                callback_data=f"unban_user_{user_id}"
            ))
            if len(unban_buttons) == 2:  # Two buttons per row
                nav_buttons.append(unban_buttons)
                unban_buttons = []
        if unban_buttons:  # Add remaining buttons
            nav_buttons.append(unban_buttons)

        # Back button
        nav_buttons.append([InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_main")])
        
        await query.edit_message_text(
            blocked_text,
            reply_markup=InlineKeyboardMarkup(nav_buttons),
            parse_mode="Markdown"
        )

    async def handle_manual_verify(query, context, user_id):
        """Handle manual verification of a user"""
        if user_id in verified_users:
            await query.answer("✅ User is already verified!")
            return
        
        # Manually verify the user
        verified_users.add(user_id)
        
        # Grant welcome spin to new user
        grant_welcome_spin(user_id)
        
        # Try to get user info from Telegram (for manual verification, we don't have direct access)
        # We'll store placeholder data that can be updated later
        user_verification_data[user_id] = {
            'referred_by_code': 'MANUAL_ADMIN',
            'referred_by_user': None,
            'join_date': datetime.now().strftime('%Y-%m-%d'),
            'verification_method': 'manual',
            'first_name': f'User_{user_id}',  # Placeholder - will be updated when user interacts
            'last_name': '',
            'username': ''
        }
        
        # Initialize rewards if needed
        initialize_user_rewards(user_id)
        
        # Save data
        save_bot_data()
        
        await query.answer(f"✅ User {user_id} manually verified!")
        
        # Refresh the member list
        await handle_view_members(query, context, page=0)

    async def handle_admin_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle admin panel button callbacks"""
        global is_shop_open, menu_image_url, menu_media, daily_announcements, minimum_order_amount, shop_unlocked, gate_message, verification_screen_message, ADMIN_USER_IDS
        
        query = update.callback_query
        if query is None:
            return
        
        await query.answer()
        print(f"🔧 ADMIN HANDLER: Processing callback '{query.data}'")  # Debug
        
        user_id = query.from_user.id
    
        
        if user_id not in ADMIN_USER_IDS:
            await query.edit_message_text("❌ This command is for admins only.")
            return
        
        data = query.data
        
        if data == "no_action":
            # Do nothing for informational buttons - just acknowledge
            await query.answer()
            return
        
        if data == "admin_change_region":
            # Show region selection buttons
            region_buttons = []
            for region in REGIONS.keys():
                region_buttons.append([InlineKeyboardButton(region, callback_data=f"admin_set_region_{region}")])
            region_buttons.append([InlineKeyboardButton("🔙 Back to Panel", callback_data="admin_main")])
            
            await query.edit_message_text(
                f"🗺️ **Change Serving Region**\n\n"
                f"📍 **Current:** {bot.location.current_serving_region}\n\n"
                f"Select new region:",
                reply_markup=InlineKeyboardMarkup(region_buttons),
                parse_mode="Markdown"
            )
            
        elif data.startswith("admin_set_region_"):
            # Set new region with specific prefix to avoid collision
            new_region = data.replace("admin_set_region_", "")
            old_region = bot.location.current_serving_region
            bot.location.current_serving_region = new_region
            
            await query.edit_message_text(
                f"✅ **Region Changed!**\n\n"
                f"📍 **From:** {old_region}\n"
                f"📍 **To:** {new_region}\n\n"
                f"🔔 All customers will now see: **{new_region.upper()}**",
                parse_mode="Markdown"
            )
            print(f"🗺️ Admin {user_id} changed serving region from '{old_region}' to '{new_region}'")
            
        elif data == "admin_check_region":
            examples = ", ".join(REGIONS[bot.location.current_serving_region])
            await query.edit_message_text(
                f"🗺️ **Current Regional Status**\n\n"
                f"📍 **Currently Serving:** {bot.location.current_serving_region}\n"
                f"🏘️ **Example Areas:** {examples}\n\n"
                f"📊 **Users in this region:** {len([uid for uid, reg in user_regions.items() if reg == bot.location.current_serving_region])}\n"
                f"🔔 **Customer Banner:** CURRENTLY SERVING: {bot.location.current_serving_region.upper()}",
                parse_mode="Markdown"
            )
        
        # =================== PRODUCT DELETION HANDLERS ===================
        elif data == "admin_delete_products":
            # Start product deletion from admin panel
            products_data = get_products_for_user(user_id)
            
            if not products_data:
                await query.edit_message_text(
                    "📦 **No Products Available**\n\n"
                    "No products are currently available to delete.\n\n"
                    "Use `/create` to add products first!",
                    parse_mode="Markdown"
                )
                return
            
            # Filter out special categories that shouldn't be deleted through this interface
            deletable_categories = {k: v for k, v in products_data.items() 
                                  if k not in ['🎉 Combo Deals', '🔒 Exclusive Menu'] and v}
            
            if not deletable_categories:
                await query.edit_message_text(
                    "📦 **No Deletable Products**\n\n"
                    "No regular products are available to delete.\n\n"
                    "Only combo deals and exclusive menu items are present, which are managed separately.",
                    parse_mode="Markdown"
                )
                return
            
            # Create category selection buttons
            category_buttons = []
            for category, products in deletable_categories.items():
                category_buttons.append([
                    InlineKeyboardButton(
                        f"{category} ({len(products)} products)",
                        callback_data=f"delete_category_{category}"
                    )
                ])
            
            category_buttons.append([InlineKeyboardButton("❌ Cancel", callback_data="delete_cancel")])
            
            # Initialize deletion session
            product_deletion_sessions[user_id] = {
                'step': 'category_selection',
                'selected_products': {},
                'categories': list(deletable_categories.keys()),
                'created_at': datetime.now()
            }
            
            await query.edit_message_text(
                f"🗑️ **DELETE PRODUCTS**\n\n"
                f"Select a category to manage:\n\n"
                f"⚠️ **Warning:** Deleted products cannot be recovered!\n"
                f"⚠️ **Limit:** Do not delete more than 2 items at a time\n"
                f"📊 **Total deletable products:** {sum(len(products) for products in deletable_categories.values())}",
                reply_markup=InlineKeyboardMarkup(category_buttons),
                parse_mode="Markdown"
            )
        
        elif data.startswith("delete_category_"):
            # Handle category selection for deletion
            category = data.replace("delete_category_", "")
            await refresh_deletion_category_view(query, user_id, category)
        
        elif data.startswith("delete_toggle_product_"):
            # Handle individual product selection toggle
            if user_id not in product_deletion_sessions:
                await query.answer("❌ Session expired. Please start again.")
                return
            
            # Parse product info
            parts = data.replace("delete_toggle_product_", "").rsplit("_", 1)
            if len(parts) != 2:
                await query.answer("❌ Invalid selection.")
                return
            
            category = parts[0]
            product_idx = int(parts[1])
            product_key = f"{category}_{product_idx}"
            
            session = product_deletion_sessions[user_id]
            selected_products = session.get('selected_products', {})
            
            # Toggle selection
            if product_key in selected_products:
                del selected_products[product_key]
                await query.answer("☐ Product deselected")
            else:
                # Get product info for confirmation
                if category in fallback_products and product_idx < len(fallback_products[category]):
                    product = fallback_products[category][product_idx]
                    selected_products[product_key] = {
                        'category': category,
                        'index': product_idx,
                        'name': product.get('name', 'Unknown'),
                        'grade': product.get('grade', 'No rating')
                    }
                    await query.answer("☑️ Product selected")
            
            # Refresh the product selection view directly
            await refresh_deletion_category_view(query, user_id, category)
        
        elif data.startswith("delete_select_all_"):
            # Handle select all products in category
            category = data.replace("delete_select_all_", "")
            
            if user_id not in product_deletion_sessions:
                await query.answer("❌ Session expired. Please start again.")
                return
            
            if category not in fallback_products:
                await query.answer("❌ Category not found.")
                return
            
            session = product_deletion_sessions[user_id]
            selected_products = session.get('selected_products', {})
            products_list = fallback_products[category]
            
            # Check if all products in this category are already selected
            category_products = [k for k in selected_products.keys() if k.startswith(category)]
            all_selected = len(category_products) == len(products_list)
            
            if all_selected:
                # Deselect all
                keys_to_remove = [k for k in selected_products.keys() if k.startswith(category)]
                for key in keys_to_remove:
                    del selected_products[key]
                await query.answer(f"☐ Deselected all {len(products_list)} products")
            else:
                # Select all
                for idx, product in enumerate(products_list):
                    product_key = f"{category}_{idx}"
                    selected_products[product_key] = {
                        'category': category,
                        'index': idx,
                        'name': product.get('name', 'Unknown'),
                        'grade': product.get('grade', 'No rating')
                    }
                await query.answer(f"☑️ Selected all {len(products_list)} products")
            
            # Refresh the product selection view directly
            await refresh_deletion_category_view(query, user_id, category)
        
        elif data.startswith("delete_confirm_"):
            # Handle deletion confirmation
            category = data.replace("delete_confirm_", "")
            
            if user_id not in product_deletion_sessions:
                await query.answer("❌ Session expired. Please start again.")
                return
            
            session = product_deletion_sessions[user_id]
            selected_products = session.get('selected_products', {})
            
            # Get selected products for this category
            category_selections = {k: v for k, v in selected_products.items() if k.startswith(category)}
            
            if not category_selections:
                await query.answer("❌ No products selected for deletion.")
                return
            
            # Create confirmation message with product details
            confirmation_text = f"⚠️ **CONFIRM DELETION**\n\n"
            confirmation_text += f"You're about to permanently delete {len(category_selections)} products from **{category}**:\n\n"
            
            for product_info in category_selections.values():
                confirmation_text += f"• **{product_info['name']}** ({product_info['grade']})\n"
            
            confirmation_text += f"\n🚫 **This action cannot be undone!**\n\n"
            confirmation_text += f"Are you sure you want to proceed?"
            
            confirmation_buttons = [
                [InlineKeyboardButton("🗑️ YES, DELETE FOREVER", callback_data=f"delete_execute_{category}")],
                [InlineKeyboardButton("❌ Cancel", callback_data=f"delete_category_{category}")]
            ]
            
            await query.edit_message_text(
                confirmation_text,
                reply_markup=InlineKeyboardMarkup(confirmation_buttons),
                parse_mode="Markdown"
            )
        
        elif data.startswith("delete_execute_"):
            # Execute the actual deletion
            category = data.replace("delete_execute_", "")
            
            if user_id not in product_deletion_sessions:
                await query.answer("❌ Session expired. Please start again.")
                return
            
            session = product_deletion_sessions[user_id]
            selected_products = session.get('selected_products', {})
            
            # Get selected products for this category
            category_selections = {k: v for k, v in selected_products.items() if k.startswith(category)}
            
            if not category_selections:
                await query.answer("❌ No products selected for deletion.")
                return
            
            # Extract indices and execute deletion
            indices_to_delete = [v['index'] for v in category_selections.values()]
            
            try:
                success, message = remove_products_from_catalog(category, indices_to_delete)
                
                if success:
                    # Clean up session
                    del product_deletion_sessions[user_id]
                    
                    await query.edit_message_text(
                        f"✅ **DELETION SUCCESSFUL**\n\n"
                        f"{message}\n\n"
                        f"📊 The product catalog has been updated.",
                        parse_mode="Markdown"
                    )
                else:
                    await query.edit_message_text(
                        f"❌ **DELETION FAILED**\n\n"
                        f"Error: {message}\n\n"
                        f"Please try again or contact support.",
                        parse_mode="Markdown"
                    )
            
            except Exception as e:
                print(f"❌ Error executing product deletion: {e}")
                await query.edit_message_text(
                    f"❌ **DELETION ERROR**\n\n"
                    f"An unexpected error occurred:\n{str(e)}\n\n"
                    f"Please try again or contact support.",
                    parse_mode="Markdown"
                )
        
        elif data == "delete_cancel":
            # Cancel deletion operation
            if user_id in product_deletion_sessions:
                del product_deletion_sessions[user_id]
            
            await query.edit_message_text(
                "❌ **DELETION CANCELLED**\n\n"
                "No products were deleted.\n\n"
                "✅ All data remains intact.",
                parse_mode="Markdown"
            )
            
        elif data == "admin_send_notification":
            # Enhanced notification system with different types
            notify_buttons = [
                # Test button and separator removed
                [InlineKeyboardButton("🚛 Location Updates", callback_data="notif_type_location")],
                [InlineKeyboardButton("🔥 Sales & Promotions", callback_data="notif_type_sales")],
                [InlineKeyboardButton("📢 General Messages", callback_data="notif_type_general")],
                [InlineKeyboardButton("✏️ Custom Notification", callback_data="notif_type_custom")],
                [InlineKeyboardButton("💥 Hard Notification (Everyone)", callback_data="notif_type_hard")],
                [InlineKeyboardButton("🔙 Back to Panel", callback_data="admin_main")]
            ]
            
            await query.edit_message_text(
                f"📢 **Enhanced Notification System**\n\n"
                f"🎯 **Choose notification type:**\n"
                f"🚛 Location alerts, delivery updates  \n"
                f"🔥 Sales, promotions, special offers\n"
                f"📢 General announcements & updates\n"
                f"✏️ Custom messages you type yourself\n"
                f"💥 **Hard notification - sends to EVERYONE**\n\n"
                f"🔕 **Muted users are automatically skipped** (except fire sales & hard notifications)",
                reply_markup=InlineKeyboardMarkup(notify_buttons),
                parse_mode="Markdown"
            )
            
        # Enhanced Notification Type Handlers
        elif data.startswith("notif_type_"):
            notification_type = data.replace("notif_type_", "")
            
            # Test notification functionality removed
            
            if notification_type == "custom":
                # Store the custom notification state for text input
                if user_id not in admin_custom_notification_state:
                    admin_custom_notification_state[user_id] = {}
                
                admin_custom_notification_state[user_id]['step'] = 'waiting_custom_message'
                
                await query.edit_message_text(
                    f"✏️ **Custom Notification**\n\n"
                    f"📝 **Please type your custom message:**\n\n"
                    f"• Your message will be sent to selected regions\n"
                    f"• You can use basic Telegram formatting\n"
                    f"• Next, you'll choose which regions to send to\n\n"
                    f"💬 **Type your message now:**",
                    parse_mode="Markdown"
                )
                return
            
            elif notification_type == "hard":
                # Get count of all verified users
                verified_count = await get_verified_user_count()
                
                # Store the hard notification state for text input
                if user_id not in admin_custom_notification_state:
                    admin_custom_notification_state[user_id] = {}
                
                admin_custom_notification_state[user_id]['step'] = 'waiting_hard_message'
                
                await query.edit_message_text(
                    f"💥 **Hard Notification (Everyone)**\n\n"
                    f"⚠️ **WARNING:** This will send to ALL verified users!\n\n"
                    f"👥 **Total Recipients:** {verified_count} verified users\n\n"
                    f"🔓 **Bypasses ALL filters:**\n"
                    f"• Muted users will receive it\n"
                    f"• Users on cooldown will receive it\n"
                    f"• Users who haven't re-upped will receive it\n\n"
                    f"📝 **Type your critical message now:**",
                    parse_mode="Markdown"
                )
                return
            
            # For all other notification types, show region selection
            await show_enhanced_region_selection(query, context, notification_type)
        
        elif data == "confirm_hard_send":
            # Send hard notification to ALL verified users (no filters)
            if user_id not in admin_custom_notification_state:
                await query.edit_message_text("❌ Session expired. Please try again.")
                return
            
            hard_message = admin_custom_notification_state[user_id].get('hard_message')
            if not hard_message:
                await query.edit_message_text("❌ Message not found. Please try again.")
                return
            
            # Get all verified user IDs (bypass all filters)
            all_user_ids = await get_all_verified_user_ids()
            
            sent_count = 0
            failed_count = 0
            
            # Send to everyone
            for target_user_id in all_user_ids:
                try:
                    await context.bot.send_message(
                        chat_id=target_user_id,
                        text=f"💥 **IMPORTANT ANNOUNCEMENT**\n\n{hard_message}",
                        parse_mode="Markdown"
                    )
                    sent_count += 1
                except Exception as e:
                    print(f"⚠️ Failed to send hard notification to user {target_user_id}: {e}")
                    failed_count += 1
            
            # Log the hard notification
            print(f"💥 HARD NOTIFICATION sent by admin {user_id} to {sent_count} users (failed: {failed_count})")
            print(f"   Message: {hard_message[:100]}...")
            
            # Clear the state
            del admin_custom_notification_state[user_id]
            
            # Send confirmation to admin
            await query.edit_message_text(
                f"✅ **Hard Notification Sent!**\n\n"
                f"📨 **Delivered:** {sent_count} users\n"
                f"❌ **Failed:** {failed_count} users\n\n"
                f"💥 **Message was sent to ALL verified users**\n"
                f"(bypassed all filters: mute, cooldown, re-up)",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("📢 Send Another", callback_data="admin_send_notification")],
                    [InlineKeyboardButton("🔙 Back to Panel", callback_data="admin_main")]
                ])
            )
            
        elif data.startswith("send_notif_"):
            # Handle sending specific notification types to selected regions
            parts = data.replace("send_notif_", "").split("_", 1)
            if len(parts) == 2:
                notif_type, region_code = parts
                await send_enhanced_notification(query, context, notif_type, region_code)
            
        elif data.startswith("multi_region_"):
            # Handle multiple region selection
            region_name = data.replace("multi_region_", "")
            
            if user_id not in admin_custom_notification_state:
                admin_custom_notification_state[user_id] = {}
            
            # Toggle region selection
            selected_regions = admin_custom_notification_state[user_id].get('selected_regions', set())
            if region_name in selected_regions:
                selected_regions.remove(region_name)
            else:
                selected_regions.add(region_name)
            
            admin_custom_notification_state[user_id]['selected_regions'] = selected_regions
            
            # Update the region selection display
            await update_multi_region_selection(query, context, user_id)
            
        elif data.startswith("multi_select_"):
            # Handle multiple region selection setup
            notification_type = data.replace("multi_select_", "")
            
            if user_id not in admin_custom_notification_state:
                admin_custom_notification_state[user_id] = {}
                
            admin_custom_notification_state[user_id]['notification_type'] = notification_type
            admin_custom_notification_state[user_id]['selected_regions'] = set()
            
            await update_multi_region_selection(query, context, user_id)
            
        elif data.startswith("send_multi_notif_"):
            # Send notification to multiple selected regions
            notification_type = data.replace("send_multi_notif_", "")
            
            if user_id not in admin_custom_notification_state:
                await query.edit_message_text("❌ No regions selected. Please try again.")
                return
                
            selected_regions = admin_custom_notification_state[user_id].get('selected_regions', set())
            if not selected_regions:
                await query.edit_message_text("❌ No regions selected. Please select regions first.")
                return
                
            # Send enhanced notification to multiple regions
            await send_multi_region_notification(query, context, notification_type, selected_regions)
            
        elif data.startswith("admin_notify_"):
            region_to_notify = data.replace("admin_notify_", "")
            
            if region_to_notify == "all":
                # Show message type options for all regions
                message_buttons = [
                    [InlineKeyboardButton("🚛 Might be heading your way - Place orders!", callback_data="msg_all_heading")],
                    [InlineKeyboardButton("🚛 Mobile & in ALL areas - Won't be long!", callback_data="msg_all_mobile_here")],
                    # Product-related button removed
                    [InlineKeyboardButton("🔙 Back to Regions", callback_data="admin_send_notification")]
                ]
                
                await query.edit_message_text(
                    f"📢 **Message Type for ALL Regions**\n\n"
                    f"Select the message to send to all regions:",
                    reply_markup=InlineKeyboardMarkup(message_buttons),
                    parse_mode="Markdown"
                )
            
            else:
                # Show message type options for specific region
                user_count = len([uid for uid, reg in user_regions.items() if reg == region_to_notify])
                muted_count = len([uid for uid, reg in user_regions.items() if reg == region_to_notify and is_user_muted(uid)])
                
                message_buttons = [
                    [InlineKeyboardButton("🚛 Might be heading your way - Place orders!", callback_data=f"msg_{region_to_notify}_heading")],
                    [InlineKeyboardButton("🚛 Mobile & in your area - Won't be long!", callback_data=f"msg_{region_to_notify}_mobile_here")],
                    [InlineKeyboardButton("🚛 Mobile & heading your way", callback_data=f"msg_{region_to_notify}_mobile_coming")],
                    [InlineKeyboardButton("🚗 On the way! (30-45 min)", callback_data=f"msg_{region_to_notify}_onway")],
                    [InlineKeyboardButton("🏃‍♂️ Getting ready! (15-20 min)", callback_data=f"msg_{region_to_notify}_ready")],
                    [InlineKeyboardButton("🚗 Shop heading your way - Order delivery", callback_data=f"msg_{region_to_notify}_general")],
                    [InlineKeyboardButton("🔙 Back to Regions", callback_data="admin_send_notification")]
                ]
                
                await query.edit_message_text(
                    f"📢 **Message Type for {region_to_notify}**\n\n"
                    f"📊 **{user_count-muted_count} active users, {muted_count} muted**\n\n"
                    f"Select the message to send:",
                    reply_markup=InlineKeyboardMarkup(message_buttons),
                    parse_mode="Markdown"
                )
                
        elif data == "admin_start_fire_sale":
            if is_sale_active:
                await query.edit_message_text("🔥 Fire sale is already active!")
                return
            
            # Apply discounts
            success = apply_fire_sale_discounts()
            if success:
                # Schedule auto-end at 2 AM EST
                await schedule_sale_end(context)
                
                # Send fire sale notification to all users
                notification_count = await send_fire_sale_notification(context)
                
                fallback_data = get_products_for_user()
                total_products = sum(len(products_list) for products_list in fallback_data.values())
                await query.edit_message_text(
                    f"🔥 **FIRE SALE ACTIVATED!** 🔥\n\n"
                    f"✅ Discounts applied to {total_products} products\n"
                    f"📢 Notification sent to {notification_count} users\n"
                    f"🕐 Sale will auto-end at 2 AM EST\n\n"
                    f"💰 **Active Discounts:**\n"
                    f"🎱 Eighths & Quarters: ${fire_sale_discounts['eighths_quarters']} OFF\n"
                    f"🥝 Halfs: ${fire_sale_discounts['halfs']} OFF\n"
                    f"🧅 Ounces: ${fire_sale_discounts['ounces']} OFF\n"
                    f"🧅🧅 2 Ounces: ${fire_sale_discounts['two_ounces']} OFF\n"
                    f"🏋️ QPs & HPs: ${fire_sale_discounts['qps_hps']} OFF\n"
                    f"🛒 Carts & Others: ${fire_sale_discounts['carts_others']} OFF",
                    parse_mode="Markdown"
                )
            else:
                await query.edit_message_text("❌ Failed to activate fire sale.")
        
        elif data == "admin_stop_fire_sale":
            if not is_sale_active:
                await query.edit_message_text("💰 No fire sale is currently active.")
                return
            
            # Restore original prices
            success = restore_original_prices()
            if success:
                # Cancel scheduled end job
                global sale_end_job
                if sale_end_job:
                    context.job_queue.scheduler.remove_job(sale_end_job.id)
                    sale_end_job = None
                
                # Send end notification
                end_message = (
                    "💰 **FIRE SALE ENDED!** 💰\n\n"
                    "Prices have been restored to normal.\n\n"
                    "🛒 Check /menu for updated pricing.\n\n"
                    "Thanks for shopping our fire sale!"
                )
                
                notification_count = 0
                for user_id_notify in user_regions.keys():
                    try:
                        await context.bot.send_message(
                            chat_id=user_id_notify,
                            text=end_message,
                            parse_mode="Markdown"
                        )
                        notification_count += 1
                    except Exception as e:
                        print(f"⚠️ Failed to send sale end notification to user {user_id_notify}: {e}")
                
                fallback_data = get_products_for_user()
                total_products = sum(len(products_list) for products_list in fallback_data.values())
                await query.edit_message_text(
                    f"💰 **FIRE SALE STOPPED!**\n\n"
                    f"✅ Original prices restored for {total_products} products\n"
                    f"📢 End notification sent to {notification_count} users\n"
                    f"🕐 Scheduled auto-end cancelled",
                    parse_mode="Markdown"
                )
            else:
                await query.edit_message_text("❌ Failed to stop fire sale.")
        
        elif data == "admin_close_shop":
            # Close the shop
            is_shop_open = False
            
            # Send shop closed notification to all users (main alert - bypasses mute settings)
            close_message = (
                "🔴 **SHOP TEMPORARILY CLOSED** 🔴\n\n"
                "We're currently closed for business.\n\n"
                "🔍 You can still browse our menu and check prices\n"
                "🛒 But ordering is temporarily disabled\n\n"
                "We'll notify you when we reopen!"
            )
            
            notification_count = 0
            for user_id_notify in user_regions.keys():
                try:
                    await context.bot.send_message(
                        chat_id=user_id_notify,
                        text=close_message,
                        parse_mode="Markdown"
                    )
                    notification_count += 1
                except Exception as e:
                    print(f"⚠️ Failed to send shop close notification to user {user_id_notify}: {e}")
            
            await query.edit_message_text(
                f"🔴 **SHOP CLOSED!**\n\n"
                f"✅ Shop status set to CLOSED\n"
                f"📢 Notification sent to {notification_count} users\n"
                f"🔍 Users can still browse but cannot add to cart",
                parse_mode="Markdown"
            )
            print(f"🔴 Shop closed by admin {user_id}")
        
        elif data == "admin_open_shop":
            # Open the shop
            is_shop_open = True
            
            # Send shop opened notification to all users (main alert - bypasses mute settings)
            open_message = (
                "🟢 **SHOP NOW OPEN!** 🟢\n\n"
                "We're back in business!\n\n"
                "🛒 You can now place orders again\n"
                "📱 Check /menu for our full selection\n\n"
                "Welcome back! 🌿"
            )
            
            notification_count = 0
            for user_id_notify in user_regions.keys():
                try:
                    await context.bot.send_message(
                        chat_id=user_id_notify,
                        text=open_message,
                        parse_mode="Markdown"
                    )
                    notification_count += 1
                except Exception as e:
                    print(f"⚠️ Failed to send shop open notification to user {user_id_notify}: {e}")
            
            await query.edit_message_text(
                f"🟢 **SHOP OPENED!**\n\n"
                f"✅ Shop status set to OPEN\n"
                f"📢 Notification sent to {notification_count} users\n"
                f"🛒 Users can now place orders normally",
                parse_mode="Markdown"
            )
            print(f"🟢 Shop opened by admin {user_id}")
        
        elif data == "admin_security_gate_settings":
            print(f"🔐 DEBUG: Security Gate Settings clicked by user {user_id}")
            print(f"🔐 DEBUG: shop_unlocked = {shop_unlocked}, gate_message = '{gate_message}'")
            await query.answer()
            print(f"🔐 DEBUG: query.answer() completed successfully")
            
            # Show security gate settings management
            gate_status = "🔓 UNLOCKED" if shop_unlocked else "🔒 LOCKED"
            print(f"🔐 DEBUG: gate_status = {gate_status}")
            current_gate_msg = gate_message if gate_message else "❌ No message set"
            verification_msg_status = "✅ Custom" if verification_screen_message else "📋 Default"
            
            security_buttons = [
                [InlineKeyboardButton(f"{'🔒 Lock Gate' if shop_unlocked else '🔓 Unlock Gate'}", 
                                     callback_data="admin_unlock_gate" if not shop_unlocked else "admin_lock_gate")],
                [InlineKeyboardButton("📝 Edit Verification Screen", callback_data="admin_edit_verification_screen")],
                [InlineKeyboardButton("📝 Set Gate Message (Unlocked)", callback_data="admin_set_gate_message")],
                [InlineKeyboardButton("🗑️ Clear Gate Message", callback_data="admin_clear_gate_message")],
                [InlineKeyboardButton("👁️ View Gate", callback_data="admin_view_gate")],
                [InlineKeyboardButton("🔙 Back to Panel", callback_data="admin_main")]
            ]
            
            await query.edit_message_text(
                f"🔐 **SECURITY GATE SETTINGS**\n\n"
                f"🚪 **Gate Status:** {gate_status}\n"
                f"🔒 **Verification Screen:** {verification_msg_status}\n"
                f"💬 **Unlocked Message:** {current_gate_msg[:30]}{'...' if len(current_gate_msg) > 30 else ''}\n\n"
                f"**Gate Control:**\n"
                f"• 🔓 **Unlocked** - Users auto-join without referral codes\n"
                f"• 🔒 **Locked** - Users need referral codes to join\n\n"
                f"**Verification Screen (Locked Mode):**\n"
                f"• Main message users see when they need a code\n"
                f"• Include contact info (phone numbers become clickable)\n"
                f"• Only 'Enter Referral Code' button shown\n\n"
                f"**Unlocked Message (Unlocked Mode):**\n"
                f"• Optional message for open access periods",
                reply_markup=InlineKeyboardMarkup(security_buttons),
                parse_mode="Markdown"
            )
        
        elif data == "admin_view_gate":
            await query.answer()
            
            # Show admin the actual gate screen as new users would see it
            if shop_unlocked:
                # Gate is unlocked - show auto-verify message with gate_message if set
                preview_msg = (
                    "👁️ **GATE PREVIEW - UNLOCKED MODE**\n\n"
                    "🔓 **Current Status:** Gate is UNLOCKED\n\n"
                    "**What new users experience:**\n"
                    "✅ Instant auto-verification when they start the bot\n"
                    "✅ No verification screen shown\n"
                    "✅ Immediately see main menu\n\n"
                )
                
                if gate_message:
                    preview_msg += f"💬 **Gate Message (if shown):**\n{gate_message}\n\n"
                else:
                    preview_msg += "💬 **No gate message set**\n\n"
                
                preview_msg += "ℹ️ *Users won't see this preview - they just get instant access*"
                
                preview_buttons = [
                    [InlineKeyboardButton("🔙 Back to Settings", callback_data="admin_security_gate_settings")]
                ]
                
                await query.edit_message_text(
                    preview_msg,
                    reply_markup=InlineKeyboardMarkup(preview_buttons),
                    parse_mode="Markdown"
                )
            else:
                # Gate is locked - show the actual verification screen plus gate message preview
                verification_text, verification_keyboard = show_verification_screen()
                
                # Add back button to admin view - convert tuple to list first
                buttons_list = list(verification_keyboard.inline_keyboard)
                buttons_list.append([InlineKeyboardButton("🔙 Back to Settings", callback_data="admin_security_gate_settings")])
                
                preview_msg = (
                    "👁️ **GATE PREVIEW - LOCKED MODE**\n\n"
                    "🔒 **Current Status:** Gate is LOCKED\n\n"
                )
                
                # Show gate message if set, with explanation
                if gate_message:
                    preview_msg += (
                        f"💬 **Your Gate Message:**\n"
                        f"{gate_message}\n\n"
                        f"ℹ️ *Note: This message ONLY appears when gate is unlocked*\n"
                        f"ℹ️ *Currently hidden because gate is locked*\n\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n\n"
                    )
                else:
                    preview_msg += "💬 **No gate message set**\n\n━━━━━━━━━━━━━━━━━━━━━━\n\n"
                
                preview_msg += f"**What new users currently see:**\n\n{verification_text}"
                
                await query.edit_message_text(
                    preview_msg,
                    reply_markup=InlineKeyboardMarkup(buttons_list),
                    parse_mode="Markdown"
                )
        
        elif data == "admin_edit_verification_screen":
            await query.answer()
            
            current_msg = verification_screen_message if verification_screen_message else "[Using default message]"
            
            await query.edit_message_text(
                "📝 **Edit Verification Screen**\n\n"
                "This is the message users see when the gate is LOCKED and they need a referral code.\n\n"
                "**Current Message:**\n"
                f"{current_msg[:200]}{'...' if len(current_msg) > 200 else ''}\n\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n\n"
                "**Type your custom verification message:**\n\n"
                "💡 **Tips:**\n"
                "• Include contact info for manual verification\n"
                "• Phone numbers become clickable (e.g., 267-742-7107)\n"
                "• Use Markdown formatting: **bold**, *italic*\n"
                "• Keep it clear and welcoming\n\n"
                "📱 **Example:**\n"
                "🔒 Welcome to TTK Menu!\n\n"
                "Text 267-742-7107 to get verified\n"
                "Or enter your referral code below\n\n"
                "Type your message in the chat...",
                parse_mode="Markdown"
            )
            context.user_data['awaiting_verification_screen_message'] = True
        
        elif data == "admin_set_gate_message":
            await query.answer()
            
            await query.edit_message_text(
                "📝 **Set Security Gate Message**\n\n"
                "Type the message you want to show users when the gate is unlocked.\n\n"
                "💡 **Examples:**\n"
                "• 'Use code 1234567 this weekend'\n"
                "• 'Open access - No referral needed today!'\n"
                "• 'Special event - All welcome'\n\n"
                "This message will appear on the verification screen.\n\n"
                "Type your gate message in the chat...",
                parse_mode="Markdown"
            )
            context.user_data['awaiting_gate_message'] = True
        
        elif data == "admin_clear_gate_message":
            await query.answer()
            
            gate_message = ""
            save_bot_data()
            
            await query.edit_message_text(
                "✅ **Gate Message Cleared**\n\n"
                "The security gate welcome message has been removed.\n\n"
                "Users will see the default verification message when the gate is unlocked.",
                parse_mode="Markdown"
            )
        
        elif data == "admin_unlock_gate":
            await query.answer()
            
            # Unlock the shop gate - allow users to join without referral codes
            shop_unlocked = True
            save_bot_data()  # Save the change to database
            
            await query.edit_message_text(
                f"🔓 **SHOP GATE UNLOCKED!**\n\n"
                f"✅ Users can now join without referral codes\n"
                f"✅ New members will be auto-verified as 'Open Gate' joiners\n"
                f"✅ All verification requirements bypassed\n\n"
                f"🔒 Use the Lock Gate button to require referrals again",
                parse_mode="Markdown"
            )
            print(f"🔓 Admin {user_id} unlocked shop gate - open access enabled")
        
        elif data == "admin_lock_gate":
            await query.answer()
            
            # Lock the shop gate - require referral codes for new users
            shop_unlocked = False
            save_bot_data()  # Save the change to database
            
            await query.edit_message_text(
                f"🔒 **SHOP GATE LOCKED!**\n\n"
                f"✅ Users now need referral codes to join\n"
                f"✅ Normal verification process restored\n"
                f"✅ Existing members remain unaffected\n\n"
                f"🔓 Use the Unlock Gate button to allow open access",
                parse_mode="Markdown"
            )
            print(f"🔒 Admin {user_id} locked shop gate - referral codes required")
                
        elif data == "admin_customize_fire_sale":
            # Show fire sale customization interface
            customize_buttons = [
                [InlineKeyboardButton(f"🎱🪙 Eighths & Quarters: ${fire_sale_discounts['eighths_quarters']}", callback_data="customize_eighths_quarters")],
                [InlineKeyboardButton(f"🥝 Halfs: ${fire_sale_discounts['halfs']}", callback_data="customize_halfs")],
                [InlineKeyboardButton(f"🧅 Ounces: ${fire_sale_discounts['ounces']}", callback_data="customize_ounces")],
                [InlineKeyboardButton(f"🧅🧅 2 Ounces: ${fire_sale_discounts['two_ounces']}", callback_data="customize_two_ounces")],
                [InlineKeyboardButton(f"🏋️ QPs & HPs: ${fire_sale_discounts['qps_hps']}", callback_data="customize_qps_hps")],
                [InlineKeyboardButton(f"🧪 Syrup: ${fire_sale_discounts['syrup']}", callback_data="customize_syrup")],
                [InlineKeyboardButton(f"💊 Pills: ${fire_sale_discounts['pills']}", callback_data="customize_pills")],
                [InlineKeyboardButton(f"🛒 Carts & Others: ${fire_sale_discounts['carts_others']}", callback_data="customize_carts_others")],
                [InlineKeyboardButton("📋 Reset to Defaults", callback_data="customize_reset_defaults")],
                [InlineKeyboardButton("🔙 Back to Panel", callback_data="admin_main")]
            ]
            
            await query.edit_message_text(
                f"⚙️ **Fire Sale Discount Customization**\n\n"
                f"📊 **Current Discount Settings:**\n"
                f"🎱🪙 **Eighths & Quarters:** ${fire_sale_discounts['eighths_quarters']} OFF\n"
                f"🥝 **Halfs:** ${fire_sale_discounts['halfs']} OFF\n"
                f"🧅 **Ounces:** ${fire_sale_discounts['ounces']} OFF\n"
                f"🧅🧅 **2 Ounces:** ${fire_sale_discounts['two_ounces']} OFF\n"
                f"🏋️ **QPs & HPs:** ${fire_sale_discounts['qps_hps']} OFF\n"
                f"🧪 **Syrup:** ${fire_sale_discounts['syrup']} OFF\n"
                f"💊 **Pills:** ${fire_sale_discounts['pills']} OFF\n"
                f"🛒 **Carts & Others:** ${fire_sale_discounts['carts_others']} OFF\n\n"
                f"💡 **Click any category to adjust its discount amount:**",
                reply_markup=InlineKeyboardMarkup(customize_buttons),
                parse_mode="Markdown"
            )
        
        elif data.startswith("customize_"):
            discount_type = data.replace("customize_", "")
            
            if discount_type == "reset_defaults":
                # Reset all discounts to default values
                fire_sale_discounts.update({
                    'eighths_quarters': 5,
                    'halfs': 7,
                    'ounces': 17,
                    'two_ounces': 20,
                    'qps_hps': 37,
                    'syrup': 15,
                    'pills': 8,
                    'carts_others': 5
                })
                
                await query.edit_message_text(
                    f"✅ **Fire Sale Discounts Reset!**\n\n"
                    f"All discounts have been restored to default values:\n"
                    f"🎱🪙 Eighths & Quarters: $5 OFF\n"
                    f"🥝 Halfs: $7 OFF\n"
                    f"🧅 Ounces: $17 OFF\n"
                    f"🧅🧅 2 Ounces: $20 OFF\n"
                    f"🏋️ QPs & HPs: $37 OFF\n"
                    f"🧪 Syrup: $15 OFF\n"
                    f"💊 Pills: $8 OFF\n"
                    f"🛒 Carts & Others: $5 OFF",
                    parse_mode="Markdown"
                )
            else:
                # Show discount adjustment buttons for specific category
                category_names = {
                    'eighths_quarters': '🎱🪙 Eighths & Quarters',
                    'halfs': '🥝 Halfs',
                    'ounces': '🧅 Ounces', 
                    'two_ounces': '🧅🧅 2 Ounces',
                    'qps_hps': '🏋️ QPs & HPs',
                    'syrup': '🧪 Syrup',
                    'pills': '💊 Pills',
                    'carts_others': '🖊️ Carts & Others'
                }
                
                current_discount = fire_sale_discounts[discount_type]
                category_name = category_names.get(discount_type, discount_type)
                
                # Create adjustment buttons
                adjustment_buttons = [
                    [InlineKeyboardButton("-$10", callback_data=f"adjust_{discount_type}_-10"),
                     InlineKeyboardButton("-$5", callback_data=f"adjust_{discount_type}_-5"),
                     InlineKeyboardButton("-$1", callback_data=f"adjust_{discount_type}_-1")],
                    [InlineKeyboardButton(f"Current: ${current_discount}", callback_data="no_action")],
                    [InlineKeyboardButton("+$1", callback_data=f"adjust_{discount_type}_1"),
                     InlineKeyboardButton("+$5", callback_data=f"adjust_{discount_type}_5"),
                     InlineKeyboardButton("+$10", callback_data=f"adjust_{discount_type}_10")],
                    [InlineKeyboardButton("🔙 Back to Customization", callback_data="admin_customize_fire_sale")]
                ]
                
                await query.edit_message_text(
                    f"⚙️ **Adjust {category_name} Discount**\n\n"
                    f"📊 **Current Discount:** ${current_discount} OFF\n\n"
                    f"💰 Use the buttons below to adjust the discount amount:\n"
                    f"💡 Minimum discount is $1, maximum is $100",
                    reply_markup=InlineKeyboardMarkup(adjustment_buttons),
                    parse_mode="Markdown"
                )
                
        elif data.startswith("adjust_"):
            # Handle discount adjustments
            parts = data.split("_")
            if len(parts) == 4:
                # For compound types like "eighths_quarters"
                discount_type = f"{parts[1]}_{parts[2]}"
                adjustment = int(parts[3])
            else:
                # For simple types like "halfs"
                discount_type = parts[1]
                adjustment = int(parts[2])
            
            # Apply adjustment with bounds checking
            current_value = fire_sale_discounts[discount_type]
            new_value = max(1, min(100, current_value + adjustment))  # Keep between $1-$100
            fire_sale_discounts[discount_type] = new_value
            
            category_names = {
                'eighths_quarters': '🎱🪙 Eighths & Quarters',
                'halfs': '🥝 Halfs',
                'ounces': '🧅 Ounces', 
                'two_ounces': '🧅🧅 2 Ounces',
                'qps_hps': '🏋️ QPs & HPs',
                'carts_others': '🛒 Carts & Others'
            }
            
            category_name = category_names.get(discount_type, discount_type)
            
            # Update the adjustment interface with new value
            adjustment_buttons = [
                [InlineKeyboardButton("-$10", callback_data=f"adjust_{discount_type}_-10"),
                 InlineKeyboardButton("-$5", callback_data=f"adjust_{discount_type}_-5"),
                 InlineKeyboardButton("-$1", callback_data=f"adjust_{discount_type}_-1")],
                [InlineKeyboardButton(f"Current: ${new_value}", callback_data="no_action")],
                [InlineKeyboardButton("+$1", callback_data=f"adjust_{discount_type}_1"),
                 InlineKeyboardButton("+$5", callback_data=f"adjust_{discount_type}_5"),
                 InlineKeyboardButton("+$10", callback_data=f"adjust_{discount_type}_10")],
                [InlineKeyboardButton("🔙 Back to Customization", callback_data="admin_customize_fire_sale")]
            ]
            
            status_msg = f"✅ Updated!" if new_value != current_value else "⚠️ At limit!"
            
            await query.edit_message_text(
                f"⚙️ **Adjust {category_name} Discount**\n\n"
                f"📊 **Current Discount:** ${new_value} OFF {status_msg}\n\n"
                f"💰 Use the buttons below to adjust the discount amount:\n"
                f"💡 Minimum discount is $1, maximum is $100",
                reply_markup=InlineKeyboardMarkup(adjustment_buttons),
                parse_mode="Markdown"
            )
                
        elif data == "admin_stats":
            # Show enhanced quick statistics
            await query.answer()
            
            # Get enhanced metrics
            verified_count, unverified_count, total_users = get_verified_unverified_counts()
            total_carts = len([cart for cart in user_cart.values() if cart])
            orders_by_time = get_orders_by_timeframe()
            customer_health = get_customer_health_breakdown()
            sale_status = "🔥 ACTIVE" if is_sale_active else "💰 INACTIVE"
            
            # Get top regions by user count
            region_stats = {}
            for region in REGIONS.keys():
                region_stats[region] = len([uid for uid, reg in user_regions.items() if reg == region])
            top_regions = sorted(region_stats.items(), key=lambda x: x[1], reverse=True)[:5]
            
            # Build enhanced quick stats display
            stats_text = f"📊 **System Statistics - Quick View**\n\n"
            
            # User Overview
            stats_text += f"**👥 Users:**\n"
            stats_text += f"├─ Total: {total_users}\n"
            stats_text += f"├─ ✅ Verified: {verified_count}\n"
            stats_text += f"└─ ⏳ Unverified: {unverified_count}\n\n"
            
            # Order Overview
            stats_text += f"**📦 Orders:**\n"
            stats_text += f"├─ Today: {orders_by_time['today']}\n"
            stats_text += f"├─ This Week: {orders_by_time['week']}\n"
            stats_text += f"└─ Total: {orders_by_time['total']}\n\n"
            
            # Customer Health Snapshot
            stats_text += f"**❤️ Customer Health:**\n"
            stats_text += f"├─ 🟢 Active: {customer_health['active']}\n"
            stats_text += f"├─ 🟡 Cooling: {customer_health['cooling']}\n"
            stats_text += f"├─ 🟠 At Risk: {customer_health['at_risk']}\n"
            stats_text += f"└─ ⚪ Never Ordered: {customer_health['never_ordered']}\n\n"
            
            # System Status
            stats_text += f"**🔧 Status:**\n"
            stats_text += f"├─ 🛒 Active Carts: {total_carts}\n"
            stats_text += f"├─ 🔥 Fire Sale: {sale_status}\n"
            stats_text += f"└─ 📍 Serving: {bot.location.current_serving_region}\n\n"
            
            # Top Regions
            stats_text += f"**🗺️ Top 5 Regions:**\n"
            for region, count in top_regions:
                stats_text += f"• {region}: {count} users\n"
            
            stats_buttons = [
                [InlineKeyboardButton("📊 View Detailed Stats", callback_data="admin_detailed_stats")],
                [InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_main")]
            ]
            
            await query.edit_message_text(
                stats_text,
                reply_markup=InlineKeyboardMarkup(stats_buttons),
                parse_mode="Markdown"
            )
            
        elif data == "admin_detailed_stats":
            # Show comprehensive detailed statistics
            await query.answer()
            
            # Gather all metrics
            verified_count, unverified_count, total_users = get_verified_unverified_counts()
            customer_health = get_customer_health_breakdown()
            new_users_week = get_new_users_count(days=7)
            new_users_month = get_new_users_count(days=30)
            
            orders_by_time = get_orders_by_timeframe()
            revenue_stats = get_revenue_stats()
            top_products = get_top_products(limit=3)
            
            spin_stats = get_spin_wheel_stats()
            referral_stats = get_referral_stats()
            notif_prefs = get_notification_preferences()
            
            orders_by_region = get_orders_by_region()[:5]
            active_regions = get_active_regions_today()
            
            # Build comprehensive stats text
            stats_text = f"📊 **Detailed Analytics Dashboard**\n\n"
            
            # =================== USER ANALYTICS ===================
            stats_text += f"**👥 USER ANALYTICS**\n"
            stats_text += f"├─ Total Registered: {total_users}\n"
            stats_text += f"├─ ✅ Verified: {verified_count} ({verified_count/total_users*100:.1f}%)\n"
            stats_text += f"├─ ⏳ Unverified: {unverified_count} ({unverified_count/total_users*100:.1f}%)\n"
            stats_text += f"├─ 🆕 New This Week: {new_users_week}\n"
            stats_text += f"└─ 🆕 New This Month: {new_users_month}\n\n"
            
            stats_text += f"**❤️ Customer Health Breakdown:**\n"
            stats_text += f"├─ 🟢 Active (≤7 days): {customer_health['active']}\n"
            stats_text += f"├─ 🟡 Cooling (8-19 days): {customer_health['cooling']}\n"
            stats_text += f"├─ 🟠 At Risk (20-30 days): {customer_health['at_risk']}\n"
            stats_text += f"└─ ⚪ Never Ordered: {customer_health['never_ordered']}\n\n"
            
            # =================== ORDER INTELLIGENCE ===================
            stats_text += f"**📦 ORDER INTELLIGENCE**\n"
            stats_text += f"├─ Today: {orders_by_time['today']}\n"
            stats_text += f"├─ This Week: {orders_by_time['week']}\n"
            stats_text += f"├─ This Month: {orders_by_time['month']}\n"
            stats_text += f"└─ All Time: {orders_by_time['total']}\n\n"
            
            stats_text += f"**💰 Revenue Metrics:**\n"
            stats_text += f"├─ Total Revenue: ${revenue_stats['total_revenue']:.2f}\n"
            stats_text += f"├─ Avg Order Value: ${revenue_stats['average_order_value']:.2f}\n"
            stats_text += f"└─ Completed Orders: {revenue_stats['order_count']}\n\n"
            
            if top_products:
                stats_text += f"**🏆 Top 3 Best Sellers:**\n"
                for i, (product, count) in enumerate(top_products, 1):
                    stats_text += f"{i}. {product}: {count} sold\n"
                stats_text += "\n"
            
            # =================== ENGAGEMENT METRICS ===================
            stats_text += f"**🎮 ENGAGEMENT METRICS**\n\n"
            
            stats_text += f"**🎡 Spin Wheel Stats:**\n"
            stats_text += f"├─ Total Spins: {spin_stats['total_spins']}\n"
            stats_text += f"├─ Users with Spins: {spin_stats['users_with_spins']}\n"
            stats_text += f"├─ Total Prizes Won: {spin_stats['total_prizes']}\n"
            stats_text += f"└─ Active Discounts: {spin_stats['active_discounts']}\n\n"
            
            stats_text += f"**🎁 Referral Performance:**\n"
            stats_text += f"├─ Active Referrers: {referral_stats['total_referrers']}\n"
            stats_text += f"├─ Total Referred: {referral_stats['total_referred']}\n"
            stats_text += f"├─ Conversion Rate: {referral_stats['conversion_rate']:.1f}%\n"
            stats_text += f"└─ Users with Rewards: {referral_stats['users_with_rewards']}\n\n"
            
            stats_text += f"**📢 Notification Preferences:**\n"
            stats_text += f"├─ 🔕 Currently Muted: {notif_prefs['muted']}/{notif_prefs['total']}\n"
            stats_text += f"├─ 📲 Auto-Alerts ON: {notif_prefs['auto_alerts_enabled']}\n"
            stats_text += f"├─ 🌞 Shop Open ON: {notif_prefs['shop_open_enabled']}\n"
            stats_text += f"├─ 🌚 Shop Close ON: {notif_prefs['shop_close_enabled']}\n"
            stats_text += f"└─ 🔥 Fire Sale ON: {notif_prefs['fire_sale_enabled']}\n\n"
            
            # =================== REGIONAL INTELLIGENCE ===================
            stats_text += f"**🗺️ REGIONAL INTELLIGENCE**\n\n"
            
            if orders_by_region:
                stats_text += f"**📊 Top 5 Regions by Orders:**\n"
                for region, count in orders_by_region:
                    stats_text += f"• {region}: {count} orders\n"
                stats_text += "\n"
            
            if active_regions:
                stats_text += f"**🟢 Active Regions Today ({len(active_regions)}):**\n"
                stats_text += ", ".join(active_regions)
                stats_text += "\n\n"
            else:
                stats_text += f"**🟢 Active Regions Today:** None yet\n\n"
            
            # =================== SYSTEM HEALTH ===================
            stats_text += f"**🔧 SYSTEM HEALTH**\n"
            stats_text += f"├─ 🛒 Active Carts: {len([cart for cart in user_cart.values() if cart])}\n"
            stats_text += f"├─ 🔥 Fire Sale: {'ACTIVE' if is_sale_active else 'INACTIVE'}\n"
            stats_text += f"├─ 🏪 Shop Status: {'OPEN' if is_shop_open else 'CLOSED'}\n"
            stats_text += f"└─ 📍 Current Region: {bot.location.current_serving_region}\n"
            
            detailed_buttons = [
                [InlineKeyboardButton("🔙 Back to Quick Stats", callback_data="admin_stats")],
                [InlineKeyboardButton("🏠 Admin Panel", callback_data="admin_main")]
            ]
            
            await query.edit_message_text(
                stats_text,
                reply_markup=InlineKeyboardMarkup(detailed_buttons),
                parse_mode="Markdown"
            )
            
        elif data == "admin_main":
            # Return to main admin panel
            sale_status = "🔥 ACTIVE" if is_sale_active else "💰 INACTIVE"
            fire_sale_button = "🛑 Stop Fire Sale" if is_sale_active else "🔥 Start Fire Sale"
            fire_sale_callback = "admin_stop_fire_sale" if is_sale_active else "admin_start_fire_sale"
            
            shop_status = "🟢 OPEN" if is_shop_open else "🔴 CLOSED"
            shop_button = "🔴 Close Shop" if is_shop_open else "🟢 Open Shop"
            shop_callback = "admin_close_shop" if is_shop_open else "admin_open_shop"
            
            gate_status = "🔓 UNLOCKED" if shop_unlocked else "🔒 LOCKED"
            gate_button = "🔒 Lock Gate" if shop_unlocked else "🔓 Unlock Gate"
            gate_callback = "admin_lock_gate" if shop_unlocked else "admin_unlock_gate"
            
            admin_buttons = [
                [InlineKeyboardButton("🗺️ Change Region", callback_data="admin_change_region")],
                [InlineKeyboardButton("📍 Check Current Region", callback_data="admin_check_region")],
                [InlineKeyboardButton(f"{shop_button} ({shop_status})", callback_data=shop_callback)],
                [InlineKeyboardButton("🔐 Security Gate Settings", callback_data="admin_security_gate_settings")],
                [InlineKeyboardButton(f"{fire_sale_button} ({sale_status})", callback_data=fire_sale_callback)],
                [InlineKeyboardButton("⚙️ Customize Fire Sale", callback_data="admin_customize_fire_sale")],
                [InlineKeyboardButton("🎉 Combo Manager", callback_data="admin_combo_manager")],
                [InlineKeyboardButton("📦 Product Manager", callback_data="admin_product_manager")],
                [InlineKeyboardButton("🎡 Spin Manager", callback_data="admin_spin_manager")],
                [InlineKeyboardButton("📏 Distance & Minimum Settings", callback_data="admin_distance_settings")],
                [InlineKeyboardButton("💳 Payment Methods", callback_data="admin_payment_methods")],
                [InlineKeyboardButton("📢 Send Notifications", callback_data="admin_send_notification")],
                [InlineKeyboardButton("📋 Main Menu Settings", callback_data="admin_main_menu_settings")],
                [InlineKeyboardButton("📊 Quick Stats", callback_data="admin_stats")],
                [InlineKeyboardButton("👥 View Members", callback_data="admin_view_members")],
                [InlineKeyboardButton("🚫 View Banned Members", callback_data="admin_view_blocked")],
                [InlineKeyboardButton("🧹 Unverify All Users", callback_data="admin_unverify_all")],
                [InlineKeyboardButton("❌ Close Panel", callback_data="admin_close")]
            ]
            
            await query.edit_message_text(
                f"🛠️ **ADMIN CONTROL PANEL** 🛠️\n\n"
                f"📍 **Current Serving:** {bot.location.current_serving_region}\n"
                f"🏪 **Shop Status:** {shop_status}\n"
                f"🚪 **Gate Status:** {gate_status}\n"
                f"🔥 **Fire Sale Status:** {sale_status}\n"
                f"👥 **Active Users:** {len(user_regions)} registered\n"
                f"🛒 **Active Carts:** {len([cart for cart in user_cart.values() if cart])}\n\n"
                f"**Quick Actions:**",
                reply_markup=InlineKeyboardMarkup(admin_buttons),
                parse_mode="Markdown"
            )
            
        # =================== MEMBER MANAGEMENT ===================
        elif data == "admin_kick_by_id":
            await query.edit_message_text(
                "👢 **Kick User by Telegram ID**\n\n"
                "Enter the Telegram ID number of the user you want to kick.\n\n"
                "**What is Kick?**\n"
                "• Removes verification (they can't see menu or get notifications)\n"
                "• They can re-verify with a valid referral code/link\n"
                "• Use this for temporary removal\n\n"
                "💡 **How to find a user's ID:**\n"
                "• It's shown in the member list above\n"
                "• Example ID: 1234567890\n\n"
                "Type the ID number in the chat...",
                parse_mode="Markdown"
            )
            context.user_data['awaiting_kick_user_id'] = True
        
        elif data == "admin_ban_by_id":
            await query.edit_message_text(
                "🚫 **Ban User by Telegram ID**\n\n"
                "Enter the Telegram ID number of the user you want to ban.\n\n"
                "**What is Ban?**\n"
                "• Permanently blocks user from accessing the bot\n"
                "• They cannot re-verify even with valid codes\n"
                "• Use this for spam/abuse\n\n"
                "💡 **How to find a user's ID:**\n"
                "• It's shown in the member list above\n"
                "• Example ID: 1234567890\n\n"
                "Type the ID number in the chat...",
                parse_mode="Markdown"
            )
            context.user_data['awaiting_ban_user_id'] = True
        
        elif data == "admin_view_members":
            # Show member list - start with page 0
            await handle_view_members(query, context, page=0)
            return
        
        elif data == "admin_competition":
            # Show competition admin dashboard
            await handle_admin_competition_dashboard(query, context)
            return
        
        elif data == "admin_comp_view_all":
            # View all competitors
            await handle_admin_view_all_competitors(query, context)
            return
        
        elif data == "admin_comp_reset_monthly":
            # Manual reset monthly counts
            await handle_admin_reset_monthly_counts(query, context)
            return
        
        elif data == "admin_comp_reset_confirm":
            # Confirm monthly reset
            await handle_admin_confirm_reset(query, context)
            return
        
        elif data == "admin_comp_view_referrals":
            # View all referral tracking
            await handle_admin_view_referral_tracking(query, context)
            return
        
        elif data == "admin_expiring":
            # Show expiring customers panel
            await handle_expiring_customers(query, context)
            return
        
        elif data.startswith("kick_inactive_"):
            # Handle kick inactive user action
            await handle_kick_inactive_user(query, context)
            return
        
        elif data.startswith("extend_grace_"):
            # Handle extend grace period action
            await handle_extend_grace_period(query, context)
            return
        
        elif data.startswith("warn_inactive_"):
            # Handle warn inactive user action
            await handle_warn_inactive_user(query, context)
            return
            
        elif data == "admin_view_blocked":
            # Show blocked users list
            await handle_view_blocked_users(query, context)
            return
            
        elif data.startswith("members_page_"):
            # Handle pagination - instant feedback before heavy operation
            page = int(data.split("_")[-1])
            await query.answer()  # Instant button response
            await handle_view_members(query, context, page=page)
            return
            
        elif data.startswith("manual_verify_"):
            # Handle manual verification
            user_to_verify = int(data.split("_")[-1])
            await handle_manual_verify(query, context, user_to_verify)
            return
            
        elif data.startswith("kick_user_"):
            # Handle user kicking
            user_to_kick = int(data.split("_")[-1])
            await handle_kick_user(query, context, user_to_kick)
            return
        
        elif data.startswith("ban_user_"):
            # Handle user banning
            user_to_ban = int(data.split("_")[-1])
            await handle_ban_user(query, context, user_to_ban)
            return
            
        elif data.startswith("unban_user_"):
            # Handle user unbanning
            user_to_unban = int(data.split("_")[-1])
            await handle_unban_user(query, context, user_to_unban)
            return
            
        elif data == "admin_unverify_all":
            # Handle unverify all users
            user_count = len(verified_users)
            blocked_count = len(blocked_users)
            verified_users.clear()
            user_verification_data.clear()
            user_referral_rewards.clear()
            user_referral_codes.clear()
            referral_tracking.clear()
            blocked_users.clear()  # Also clear blocked users for fresh testing
            
            # Clear hidden access and purchase counts to prevent persistence issues
            hidden_unlocked.clear()
            user_purchase_count.clear()
            
            # Save data
            save_bot_data()
            
            await query.edit_message_text(
                f"✅ **All Users Reset**\n\n"
                f"🧹 Cleared {user_count} verified users\n"
                f"🚫 Cleared {blocked_count} blocked users\n"
                f"🔄 Reset all referral data\n"
                f"🎯 Ready for fresh testing\n\n"
                f"Users will need to verify again with referral codes.\n\n"
                f"[🔙 Back to Admin Panel]",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_main")
                ]]),
                parse_mode="Markdown"
            )
            
            print(f"🧪 ADMIN: Unverified all {user_count} users for testing")
            return
        
        # Test notification functionality removed
        
        elif data.startswith("admin_ping_"):
            # Handle region-specific notifications
            region_to_ping = data.replace("admin_ping_", "")
            ping_message = "🚗 **Shop Heading Your Way!**\n\nWe're heading to deliver an order near your area - check /menu if you need anything!\n\n⚡ **Order now for faster ETA times and lower minimum order amounts.** If we're further out when you order, there's a chance we can't make it to you if your order doesn't hit the required minimum amount."
            
            notification_count = 0
            muted_count = 0
            
            if region_to_ping == "all":
                # Ping all regions
                for user_id_notify in user_regions.keys():
                    if is_user_muted(user_id_notify):
                        muted_count += 1
                        continue
                    
                    try:
                        await context.bot.send_message(
                            chat_id=user_id_notify,
                            text=ping_message,
                            parse_mode="Markdown"
                        )
                        notification_count += 1
                    except Exception as e:
                        print(f"⚠️ Failed to ping user {user_id_notify}: {e}")
                
                result_text = f"✅ Ping sent to {notification_count} users in ALL regions!"
            else:
                # Ping specific region
                for user_id_notify, reg in user_regions.items():
                    if reg == region_to_ping:
                        if is_user_muted(user_id_notify):
                            muted_count += 1
                            continue
                        
                        try:
                            await context.bot.send_message(
                                chat_id=user_id_notify,
                                text=ping_message,
                                parse_mode="Markdown"
                            )
                            notification_count += 1
                        except Exception as e:
                            print(f"⚠️ Failed to ping user {user_id_notify}: {e}")
                
                result_text = f"✅ Ping sent to {notification_count} users in {region_to_ping}!"
            
            if muted_count > 0:
                result_text += f"\n🔕 ({muted_count} users skipped - notifications muted)"
            
            # Keep the original admin buttons available
            await query.edit_message_text(
                query.message.text + f"\n\n{result_text}",
                reply_markup=query.message.reply_markup,
                parse_mode="Markdown"
            )
        
        elif data == "separator":
            # Ignore clicks on separator
            await query.answer("This is just a separator")
        
        elif data == "back_to_order":
            # Preserve the original order message with clickable customer names
            await query.answer("Options closed - original order notification preserved")
            
        elif data == "admin_combo_manager":
            # NEW: Show dynamic combo template management interface
            enabled_templates = [t for t in combo_templates if t.get('enabled', True)]
            total_discounts = sum(t.get('discount_amount', 0) for t in enabled_templates)
            
            template_buttons = [
                [InlineKeyboardButton("🎯 Template Manager", callback_data="admin_template_manager")],
                [InlineKeyboardButton("📊 View Templates", callback_data="admin_view_templates")],
                [InlineKeyboardButton("🔙 Back to Panel", callback_data="admin_main")]
            ]
            
            await query.edit_message_text(
                f"🎯 **NEW: Combo Template System**\n\n"
                f"📊 **Active Templates:** {len(enabled_templates)}\n"
                f"📈 **Average Discount:** ${total_discounts // len(enabled_templates) if enabled_templates else 0}\n"
                f"**Dynamic combo creation with customizable discounts!**",
                reply_markup=InlineKeyboardMarkup(template_buttons),
                parse_mode="Markdown"
            )
        
        elif data == "admin_product_manager":
            # NEW: Show product enable/disable management interface
            # Load all products for admin operations
            load_all_products_for_admin()
            
            total_products = 0
            enabled_products = 0
            disabled_products = 0
            
            for category, products in fallback_products.items():
                total_products += len(products)
                for product in products:
                    if product.get('disabled', False):
                        disabled_products += 1
                    else:
                        enabled_products += 1
            
            product_buttons = [
                [InlineKeyboardButton("✏️ Edit Products", callback_data="admin_edit_products")],
                [InlineKeyboardButton("🔄 Enable/Disable Products", callback_data="admin_toggle_products")],
                [InlineKeyboardButton("🗑️ Delete Products", callback_data="admin_delete_products")],
                [InlineKeyboardButton("📊 View All Products", callback_data="admin_view_products")],
                [InlineKeyboardButton("🔙 Back to Panel", callback_data="admin_main")]
            ]
            
            await query.edit_message_text(
                f"📦 **Product Manager**\n\n"
                f"📊 **Total Products:** {total_products}\n"
                f"✅ **Available:** {enabled_products}\n"
                f"❌ **Out of Stock:** {disabled_products}\n\n"
                f"**Manage product availability and inventory control.**",
                reply_markup=InlineKeyboardMarkup(product_buttons),
                parse_mode="Markdown"
            )
        
        # =================== PAYMENT METHODS MANAGEMENT ===================
        elif data == "admin_payment_methods":
            # Show payment methods management screen
            apple_pay = payment_methods.get('apple_pay_number', '')
            zelle = payment_methods.get('zelle_number', '')
            cashapp = payment_methods.get('cashapp_cashtag', '')
            cashapp_link = payment_methods.get('cashapp_link', '')
            description = payment_methods.get('payment_description', '')
            
            # Format display values
            apple_display = f"`{apple_pay}`" if apple_pay else "_Not set_"
            zelle_display = f"`{zelle}`" if zelle else "_Not set_"
            cashapp_display = f"`{cashapp}`" if cashapp else "_Not set_"
            link_display = f"`{cashapp_link[:30]}...`" if len(cashapp_link) > 30 else (f"`{cashapp_link}`" if cashapp_link else "_Not set_")
            desc_display = description[:50] + "..." if len(description) > 50 else description
            
            payment_buttons = [
                [InlineKeyboardButton(f"🍎 Apple Pay: {apple_pay or 'Not set'}", callback_data="payment_edit_applepay")],
                [InlineKeyboardButton(f"💵 Zelle: {zelle or 'Not set'}", callback_data="payment_edit_zelle")],
                [InlineKeyboardButton(f"💰 Cash App: {cashapp or 'Not set'}", callback_data="payment_edit_cashapp")],
                [InlineKeyboardButton(f"🔗 Cash App Link: {cashapp_link[:20] + '...' if len(cashapp_link) > 20 else (cashapp_link or 'Not set')}", callback_data="payment_edit_cashapp_link")],
                [InlineKeyboardButton("📝 Edit Description", callback_data="payment_edit_description")],
                [InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_main")]
            ]
            
            await query.edit_message_text(
                f"💳 **Payment Methods Manager**\n\n"
                f"**Current Settings:**\n\n"
                f"🍎 **Apple Pay:** {apple_display}\n"
                f"💵 **Zelle:** {zelle_display}\n"
                f"💰 **Cash App:** {cashapp_display}\n"
                f"🔗 **Cash App Link:** {link_display}\n\n"
                f"📝 **Payment Description:**\n{desc_display}\n\n"
                f"💡 Click buttons above to edit payment information",
                reply_markup=InlineKeyboardMarkup(payment_buttons),
                parse_mode="Markdown"
            )
        
        elif data == "payment_edit_applepay":
            # Prompt for Apple Pay number
            payment_edit_state[user_id] = {'field': 'apple_pay_number'}
            await query.edit_message_text(
                "🍎 **Edit Apple Pay Number**\n\n"
                "Please enter the Apple Pay phone number:\n\n"
                "💡 Example: +1234567890 or 1234567890\n\n"
                "Type the number in the chat...",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="admin_payment_methods")]]),
                parse_mode="Markdown"
            )
        
        elif data == "payment_edit_zelle":
            # Prompt for Zelle number
            payment_edit_state[user_id] = {'field': 'zelle_number'}
            await query.edit_message_text(
                "💵 **Edit Zelle Number**\n\n"
                "Please enter the Zelle phone number or email:\n\n"
                "💡 Example: +1234567890 or email@example.com\n\n"
                "Type the number/email in the chat...",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="admin_payment_methods")]]),
                parse_mode="Markdown"
            )
        
        elif data == "payment_edit_cashapp":
            # Prompt for Cash App cashtag
            payment_edit_state[user_id] = {'field': 'cashapp_cashtag'}
            await query.edit_message_text(
                "💰 **Edit Cash App Cashtag**\n\n"
                "Please enter the Cash App $cashtag:\n\n"
                "💡 Example: $YourCashtag\n\n"
                "Type the cashtag in the chat...",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="admin_payment_methods")]]),
                parse_mode="Markdown"
            )
        
        elif data == "payment_edit_cashapp_link":
            # Prompt for Cash App link
            payment_edit_state[user_id] = {'field': 'cashapp_link'}
            await query.edit_message_text(
                "🔗 **Edit Cash App Link**\n\n"
                "Please enter the Cash App payment link:\n\n"
                "💡 Example: https://cash.app/$YourCashtag\n\n"
                "Type the link in the chat...",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="admin_payment_methods")]]),
                parse_mode="Markdown"
            )
        
        elif data == "payment_edit_description":
            # Prompt for payment description
            payment_edit_state[user_id] = {'field': 'payment_description'}
            current_desc = payment_methods.get('payment_description', '')
            await query.edit_message_text(
                f"📝 **Edit Payment Description**\n\n"
                f"**Current:** {current_desc}\n\n"
                f"Please enter the new payment description:\n\n"
                f"💡 This message will be shown to customers with their order confirmation\n\n"
                f"Type the description in the chat...",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="admin_payment_methods")]]),
                parse_mode="Markdown"
            )
        
        elif data == "admin_minimum_order":
            # Redirect to new distance-based settings
            global allow_conditional_orders, distance_tiers
            soft_block_status = "✅ ENABLED" if allow_conditional_orders else "❌ DISABLED"
            
            # Build tier display
            tier_display = ""
            for range_str, minimum in distance_tiers.items():
                tier_display += f"• {range_str} min drive = ${minimum:.2f}\n"
            
            distance_buttons = [
                [InlineKeyboardButton(f"🔄 Toggle Soft Blocking ({soft_block_status})", callback_data="admin_toggle_soft_block")],
                [InlineKeyboardButton("📏 Edit Distance Tiers", callback_data="admin_edit_distance_tiers")],
                [InlineKeyboardButton("📊 View Conditional Orders", callback_data="admin_view_conditional_orders")],
                [InlineKeyboardButton("🔙 Back to Panel", callback_data="admin_main")]
            ]
            
            await query.edit_message_text(
                f"💰 **Dynamic Minimum Order System**\n\n"
                f"**Soft Blocking:** {soft_block_status}\n"
                f"When enabled, users below minimum can still place orders with a warning.\n\n"
                f"**Distance-Based Minimums:**\n{tier_display}\n"
                f"💡 Minimum adjusts based on driving time from driver location to customer.\n\n"
                f"**Conditional Orders:** Orders below minimum that were allowed through soft blocking.",
                reply_markup=InlineKeyboardMarkup(distance_buttons),
                parse_mode="Markdown"
            )
        
        elif data == "admin_change_minimum":
            # Simple interface with only custom amount option
            change_buttons = [
                [InlineKeyboardButton("✏️ Enter Custom Amount", callback_data="admin_custom_minimum")],
                [InlineKeyboardButton("🔙 Back", callback_data="admin_minimum_order")]
            ]
            
            await query.edit_message_text(
                f"💲 **Change Minimum Order Amount**\n\n"
                f"**Current:** ${minimum_order_amount:.2f}\n\n"
                f"Click the button below to enter a new amount:\n\n"
                f"💡 **Recommended:** $25-$40 for optimal delivery economics",
                reply_markup=InlineKeyboardMarkup(change_buttons),
                parse_mode="Markdown"
            )
        
        elif data == "admin_view_minimum":
            # Show detailed view of current minimum order setting
            await query.edit_message_text(
                f"📊 **Current Minimum Order Details**\n\n"
                f"💰 **Amount:** ${minimum_order_amount:.2f}\n"
                f"🎯 **Status:** {'✅ Active' if minimum_order_amount > 0 else '❌ Disabled'}\n\n"
                f"**User Experience:**\n"
                f"• Cart total calculated with discounts\n"
                f"• Blocks checkout if under minimum\n"
                f"• Shows helpful message to add more items\n"
                f"• Suggests waiting for mobile service\n\n"
                f"**Last Updated:** System managed",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("💲 Change Amount", callback_data="admin_change_minimum")],
                    [InlineKeyboardButton("🔙 Back", callback_data="admin_minimum_order")]
                ]),
                parse_mode="Markdown"
            )
        
        elif data == "admin_custom_minimum":
            # Set up custom minimum order input
            admin_custom_minimum_state[query.from_user.id] = True
            
            await query.edit_message_text(
                f"✏️ **Enter Custom Minimum Amount**\n\n"
                f"**Current:** ${minimum_order_amount:.2f}\n\n"
                f"💬 **Type the new minimum amount below:**\n"
                f"(Send your message in the chat)\n\n"
                f"💡 **Examples:**\n"
                f"• `25` for $25.00\n"
                f"• `32.50` for $32.50\n"
                f"• `40` for $40.00\n\n"
                f"📝 **Enter amount only (no $ symbol needed)**",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("❌ Cancel", callback_data="admin_minimum_order")]
                ]),
                parse_mode="Markdown"
            )
        
        elif data == "admin_distance_settings":
            # Show distance-based minimum order settings
            soft_block_status = "✅ ENABLED" if allow_conditional_orders else "❌ DISABLED"
            
            # Build tier display
            tier_display = ""
            for range_str, minimum in distance_tiers.items():
                tier_display += f"• {range_str} min drive = ${minimum:.2f}\n"
            
            distance_buttons = [
                [InlineKeyboardButton(f"🔄 Toggle Soft Blocking ({soft_block_status})", callback_data="admin_toggle_soft_block")],
                [InlineKeyboardButton("📏 Edit Distance Tiers", callback_data="admin_edit_distance_tiers")],
                [InlineKeyboardButton("📊 View Conditional Orders", callback_data="admin_view_conditional_orders")],
                [InlineKeyboardButton("🔙 Back to Panel", callback_data="admin_main")]
            ]
            
            await query.edit_message_text(
                f"📏 **Distance & Minimum Order Settings**\n\n"
                f"**Soft Blocking:** {soft_block_status}\n"
                f"When enabled, users below minimum can still place orders with a warning.\n\n"
                f"**Distance-Based Minimums:**\n{tier_display}\n"
                f"💡 Minimum adjusts based on driving time from driver location.\n\n"
                f"**Conditional Orders:** Orders below minimum that were allowed through soft blocking.",
                reply_markup=InlineKeyboardMarkup(distance_buttons),
                parse_mode="Markdown"
            )
        
        elif data == "admin_toggle_soft_block":
            # Toggle soft blocking on/off
            allow_conditional_orders = not allow_conditional_orders
            save_bot_data()
            
            status = "✅ ENABLED" if allow_conditional_orders else "❌ DISABLED"
            
            await query.answer(f"Soft blocking is now {status}!")
            
            # Refresh the distance settings page
            tier_display = ""
            for range_str, minimum in distance_tiers.items():
                tier_display += f"• {range_str} min drive = ${minimum:.2f}\n"
            
            distance_buttons = [
                [InlineKeyboardButton(f"🔄 Toggle Soft Blocking ({status})", callback_data="admin_toggle_soft_block")],
                [InlineKeyboardButton("📏 Edit Distance Tiers", callback_data="admin_edit_distance_tiers")],
                [InlineKeyboardButton("📊 View Conditional Orders", callback_data="admin_view_conditional_orders")],
                [InlineKeyboardButton("🔙 Back to Panel", callback_data="admin_main")]
            ]
            
            await query.edit_message_text(
                f"📏 **Distance & Minimum Order Settings**\n\n"
                f"**Soft Blocking:** {status}\n"
                f"When enabled, users below minimum can still place orders with a warning.\n\n"
                f"**Distance-Based Minimums:**\n{tier_display}\n"
                f"💡 Minimum adjusts based on driving time from driver location.\n\n"
                f"**Conditional Orders:** Orders below minimum that were allowed through soft blocking.",
                reply_markup=InlineKeyboardMarkup(distance_buttons),
                parse_mode="Markdown"
            )
        
        elif data == "admin_edit_distance_tiers":
            # Show current tiers with edit options
            tier_display = ""
            tier_buttons = []
            
            for idx, (range_str, minimum) in enumerate(distance_tiers.items()):
                tier_display += f"{idx+1}. **{range_str} min** = ${minimum:.2f}\n"
                tier_buttons.append([InlineKeyboardButton(f"Edit Tier {idx+1}: {range_str}min", callback_data=f"admin_edit_tier_{range_str}")])
            
            tier_buttons.append([InlineKeyboardButton("🔙 Back", callback_data="admin_distance_settings")])
            
            await query.edit_message_text(
                f"📏 **Edit Distance Tiers**\n\n"
                f"**Current Configuration:**\n{tier_display}\n"
                f"Select a tier to edit its minimum order amount:",
                reply_markup=InlineKeyboardMarkup(tier_buttons),
                parse_mode="Markdown"
            )
        
        elif data.startswith("admin_edit_tier_"):
            # Edit specific tier
            range_str = data.replace("admin_edit_tier_", "")
            current_minimum = distance_tiers.get(range_str, 0)
            
            context.user_data['editing_tier_range'] = range_str
            context.user_data['awaiting_tier_minimum'] = True
            
            await query.edit_message_text(
                f"✏️ **Edit Distance Tier**\n\n"
                f"**Drive Time Range:** {range_str} minutes\n"
                f"**Current Minimum:** ${current_minimum:.2f}\n\n"
                f"💬 **Type the new minimum amount:**\n"
                f"(Send your message in the chat)\n\n"
                f"💡 Examples: `30`, `45.50`, `65`",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("❌ Cancel", callback_data="admin_edit_distance_tiers")]
                ]),
                parse_mode="Markdown"
            )
        
        elif data == "admin_view_conditional_orders":
            # Show all conditional orders across all users
            conditional_orders = []
            
            for uid, orders in user_orders.items():
                for order in orders:
                    if order.get('is_conditional', False):
                        conditional_orders.append({
                            'order_id': order['order_id'],
                            'user_id': uid,
                            'user_name': order.get('user_name', 'Unknown'),
                            'total': order['total'],
                            'timestamp': order['timestamp'],
                            'status': order.get('status', 'pending')
                        })
            
            if not conditional_orders:
                await query.edit_message_text(
                    "📊 **Conditional Orders**\n\n"
                    "No conditional orders found.\n\n"
                    "Conditional orders are placed when users proceed despite being below the minimum order amount.",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🔙 Back", callback_data="admin_distance_settings")]
                    ]),
                    parse_mode="Markdown"
                )
            else:
                # Display conditional orders
                order_text = "📊 **Conditional Orders**\n\n"
                order_text += f"Found {len(conditional_orders)} conditional order(s):\n\n"
                
                for co in conditional_orders[:10]:  # Limit to 10 for readability
                    order_text += (
                        f"⚠️ **Order #{co['order_id']}**\n"
                        f"👤 {co['user_name']} (ID: {co['user_id']})\n"
                        f"💰 Total: ${co['total']}\n"
                        f"📅 {co['timestamp']}\n"
                        f"🔄 Status: {co['status']}\n\n"
                    )
                
                if len(conditional_orders) > 10:
                    order_text += f"... and {len(conditional_orders) - 10} more\n"
                
                await query.edit_message_text(
                    order_text,
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🔙 Back", callback_data="admin_distance_settings")]
                    ]),
                    parse_mode="Markdown"
                )
            
        elif data == "admin_toggle_products":
            # Show products for enabling/disabling
            # Load all products for admin operations
            load_all_products_for_admin()
            
            toggle_buttons = []
            
            for category, products in fallback_products.items():
                for i, product in enumerate(products):
                    current_status = "❌ OUT OF STOCK" if product.get('disabled', False) else "✅ Available"
                    product_name = product['name'][:25]  # Truncate long names for button display
                    toggle_buttons.append([InlineKeyboardButton(
                        f"{current_status} {product_name}", 
                        callback_data=f"toggle_product_{category}_{i}"
                    )])
            
            toggle_buttons.append([InlineKeyboardButton("🔙 Back", callback_data="admin_product_manager")])
            
            await query.edit_message_text(
                f"🔄 **Enable/Disable Products**\n\n"
                f"Click to toggle product availability:",
                reply_markup=InlineKeyboardMarkup(toggle_buttons),
                parse_mode="Markdown"
            )
        
        elif data == "admin_view_products":
            # Show all products with their status
            # Load all products for admin operations
            load_all_products_for_admin()
            
            product_text = "📦 **All Products Overview**\n\n"
            
            for category, products in fallback_products.items():
                product_text += f"**{category}**\n"
                for product in products:
                    status = "❌ OUT OF STOCK" if product.get('disabled', False) else "✅ Available"
                    visible = "👁️ Visible" if product.get('visible', True) else "🙈 Hidden"
                    product_text += f"• {status} {product['name']} ({visible})\n"
                product_text += "\n"
            
            await query.edit_message_text(
                product_text,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="admin_product_manager")]]),
                parse_mode="Markdown"
            )
        
        elif data == "admin_edit_products":
            # Show category selection for product editing
            # CRITICAL: Admin authorization check (already in admin_callbacks but double-check)
            if user_id not in ADMIN_USER_IDS:
                await query.answer("❌ Access denied - Admin only", show_alert=True)
                return
            
            # Load all products for admin editing
            load_all_products_for_admin()
            
            category_buttons = []
            
            for category, products in fallback_products.items():
                product_count = len(products)
                category_buttons.append([InlineKeyboardButton(
                    f"{category} Products ({product_count} items)", 
                    callback_data=f"edit_category_{category}"
                )])
            
            category_buttons.append([InlineKeyboardButton("🔙 Back", callback_data="admin_product_manager")])
            
            await query.edit_message_text(
                f"✏️ **Edit Products**\n\n"
                f"Select a category to edit:\n\n"
                f"🌿 Modify product names, prices, and star ratings\n"
                f"⭐ Change quality ratings (1-5 stars)\n"
                f"💰 Add, edit, or remove price tiers\n\n"
                f"**Choose a category:**",
                reply_markup=InlineKeyboardMarkup(category_buttons),
                parse_mode="Markdown"
            )
        
        elif data == "admin_spin_manager":
            # Main spin manager interface
            if user_id not in ADMIN_USER_IDS:
                await query.answer("❌ Access denied - Admin only", show_alert=True)
                return
            
            # Get all users with spin data from database
            try:
                with get_db_connection() as conn:
                    if not conn:
                        raise Exception("Database connection failed")
                    cursor = conn.cursor()
                    cursor.execute("""
                        SELECT user_id, spin_count, last_spin_time, has_received_first_spin_bonus
                        FROM user_spins
                        ORDER BY spin_count DESC
                    """)
                    spin_users = cursor.fetchall()
                    
                    # Check current rigging status
                    rigging_active = is_spin_rigging_enabled()
                    rig_button_text = "🎲 Rig Spins: OFF ❌" if not rigging_active else "🎲 Rig Spins: ON ✅"
                    rig_status_emoji = "⚠️ RIGGED" if rigging_active else "✅ Normal Odds"
                    
                    spin_buttons = [
                        [InlineKeyboardButton(rig_button_text, callback_data="admin_toggle_spin_rigging")],
                        [InlineKeyboardButton("👥 View All User Spins", callback_data="admin_view_all_spins")],
                        [InlineKeyboardButton("➕ Add Spins to User", callback_data="admin_add_spins_menu")],
                        [InlineKeyboardButton("➖ Remove Spins from User", callback_data="admin_remove_spins_menu")],
                        [InlineKeyboardButton("🔄 Reset User Cooldown", callback_data="admin_reset_cooldown_menu")],
                        [InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_main")]
                    ]
                    
                    total_spins = sum(row[1] for row in spin_users) if spin_users else 0
                    users_with_spins = len([row for row in spin_users if row[1] > 0]) if spin_users else 0
                    
                    await query.edit_message_text(
                        f"🎡 **Spin Manager**\n\n"
                        f"📊 **Overview:**\n"
                        f"• Total users tracked: {len(spin_users) if spin_users else 0}\n"
                        f"• Users with spins: {users_with_spins}\n"
                        f"• Total spins available: {total_spins}\n"
                        f"• Spin Rigging: {rig_status_emoji}\n\n"
                        f"**Management Options:**",
                        reply_markup=InlineKeyboardMarkup(spin_buttons),
                        parse_mode="Markdown"
                    )
            except Exception as e:
                print(f"❌ Error loading spin data: {e}")
                error_type = "Database connection error" if "SSL" in str(e) or "connection" in str(e).lower() else "Unknown error"
                await query.edit_message_text(
                    f"🎡 **Spin Manager**\n\n"
                    f"❌ **{error_type}**\n\n"
                    f"The database connection is temporarily unavailable.\n\n"
                    f"**What to do:**\n"
                    f"• Click 🔄 Retry below\n"
                    f"• Or wait a few seconds and try again\n\n"
                    f"_Technical: {str(e)[:100]}_",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🔄 Retry", callback_data="admin_spin_manager")],
                        [InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_main")]
                    ]),
                    parse_mode="Markdown"
                )
        
        elif data == "admin_toggle_spin_rigging":
            # Toggle spin rigging ON/OFF
            print(f"🎲 DEBUG: Spin rigging button clicked by user {user_id}")
            
            # IMMEDIATE response to clear loading state
            await query.answer("🎲 Processing spin rigging toggle...", show_alert=False)
            
            if user_id not in ADMIN_USER_IDS:
                print(f"❌ DEBUG: User {user_id} denied - not an admin")
                await query.answer("❌ Access denied - Admin only", show_alert=True)
                return
            
            print(f"✅ DEBUG: User {user_id} is admin, proceeding with toggle")
            
            # Get current status and toggle it
            current_status = is_spin_rigging_enabled()
            print(f"🔍 DEBUG: Current rigging status: {current_status}")
            new_status = not current_status
            print(f"🔄 DEBUG: New rigging status will be: {new_status}")
            
            # Update the database
            print(f"💾 DEBUG: Updating database with new status: {new_status}")
            if set_spin_rigging_enabled(new_status):
                print(f"✅ DEBUG: Database updated successfully to {new_status}")
                status_text = "🎲 ENABLED ✅" if new_status else "❌ DISABLED"
                impact_text = "ALL SPINS WILL LOSE" if new_status else "Normal odds restored"
                
                await query.answer(f"Spin Rigging {status_text}", show_alert=True)
                
                # Refresh the spin manager to show updated status
                # Re-query the database to get spin data
                print(f"🔄 DEBUG: Refreshing spin manager screen...")
                try:
                    with get_db_connection() as conn:
                        if not conn:
                            print(f"❌ DEBUG: Database connection failed!")
                            raise Exception("Database connection failed")
                        cursor = conn.cursor()
                        print(f"📊 DEBUG: Querying user spins data...")
                        cursor.execute("""
                            SELECT user_id, spin_count, last_spin_time, has_received_first_spin_bonus
                            FROM user_spins
                            ORDER BY spin_count DESC
                        """)
                        spin_users = cursor.fetchall()
                        print(f"📊 DEBUG: Found {len(spin_users) if spin_users else 0} users with spin data")
                        
                        # Check current rigging status (now updated)
                        rigging_active = is_spin_rigging_enabled()
                        print(f"🔍 DEBUG: Verified rigging status from DB: {rigging_active}")
                        rig_button_text = "🎲 Rig Spins: OFF ❌" if not rigging_active else "🎲 Rig Spins: ON ✅"
                        rig_status_emoji = "⚠️ RIGGED" if rigging_active else "✅ Normal Odds"
                        
                        spin_buttons = [
                            [InlineKeyboardButton(rig_button_text, callback_data="admin_toggle_spin_rigging")],
                            [InlineKeyboardButton("👥 View All User Spins", callback_data="admin_view_all_spins")],
                            [InlineKeyboardButton("➕ Add Spins to User", callback_data="admin_add_spins_menu")],
                            [InlineKeyboardButton("➖ Remove Spins from User", callback_data="admin_remove_spins_menu")],
                            [InlineKeyboardButton("🔄 Reset User Cooldown", callback_data="admin_reset_cooldown_menu")],
                            [InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_main")]
                        ]
                        
                        total_spins = sum(row[1] for row in spin_users) if spin_users else 0
                        users_with_spins = len([row for row in spin_users if row[1] > 0]) if spin_users else 0
                        
                        print(f"📝 DEBUG: Updating message text with new rigging status")
                        await query.edit_message_text(
                            f"🎡 **Spin Manager**\n\n"
                            f"📊 **Overview:**\n"
                            f"• Total users tracked: {len(spin_users) if spin_users else 0}\n"
                            f"• Users with spins: {users_with_spins}\n"
                            f"• Total spins available: {total_spins}\n"
                            f"• Spin Rigging: {rig_status_emoji}\n\n"
                            f"⚠️ **Rigging Status Changed!**\n"
                            f"• {impact_text}\n\n"
                            f"**Management Options:**",
                            reply_markup=InlineKeyboardMarkup(spin_buttons),
                            parse_mode="Markdown"
                        )
                        print(f"✅ DEBUG: Spin manager screen updated successfully!")
                except Exception as e:
                    print(f"❌ DEBUG: Error refreshing spin manager: {e}")
                    import traceback
                    traceback.print_exc()
                    await query.edit_message_text(
                        f"✅ Spin rigging toggled to: {status_text}\n\n{impact_text}",
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Spin Manager", callback_data="admin_spin_manager")]]),
                        parse_mode="Markdown"
                    )
            else:
                print(f"❌ DEBUG: Failed to update database with new status!")
                await query.answer("❌ Failed to toggle spin rigging", show_alert=True)
        
        elif data == "admin_view_all_spins":
            # View all users with their spin data
            if user_id not in ADMIN_USER_IDS:
                await query.answer("❌ Access denied - Admin only", show_alert=True)
                return
            
            try:
                with get_db_connection() as conn:
                    if not conn:
                        raise Exception("Database connection failed")
                    cursor = conn.cursor()
                    cursor.execute("""
                        SELECT user_id, spin_count, last_spin_time, has_received_first_spin_bonus
                        FROM user_spins
                        ORDER BY spin_count DESC
                    """)
                    spin_users = cursor.fetchall()
                    
                    if not spin_users:
                        await query.edit_message_text(
                            f"📭 **No Spin Data**\n\n"
                            f"No users have spin data yet.\n"
                            f"Users will appear here after placing orders or claiming welcome spins.",
                            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="admin_spin_manager")]]),
                            parse_mode="Markdown"
                        )
                        return
                    
                    spin_text = f"🎡 **User Spin Data** ({len(spin_users)} users)\n\n"
                    
                    for user_data in spin_users[:15]:
                        user_spin_id, spin_count, last_spin, welcome_claimed = user_data
                        
                        # Get user name from verification data
                        verification_data = user_verification_data.get(user_spin_id, {})
                        first_name = verification_data.get('first_name', f'User_{user_spin_id}')
                        
                        # Format last spin time
                        if last_spin:
                            try:
                                last_spin_dt = datetime.fromisoformat(last_spin)
                                time_since = datetime.now() - last_spin_dt
                                if time_since.total_seconds() < 86400:
                                    hours_left = 24 - (time_since.total_seconds() / 3600)
                                    cooldown_status = f"⏳ {hours_left:.1f}h cooldown"
                                else:
                                    cooldown_status = "✅ Can spin"
                            except:
                                cooldown_status = "Unknown"
                        else:
                            cooldown_status = "✅ Never spun"
                        
                        welcome_status = "✅" if welcome_claimed else "❌"
                        
                        spin_text += f"**{first_name}** (ID: {user_spin_id})\n"
                        spin_text += f"  🎰 Spins: {spin_count} | {cooldown_status}\n"
                        spin_text += f"  🎁 Welcome: {welcome_status}\n\n"
                    
                    if len(spin_users) > 15:
                        spin_text += f"_Showing first 15 of {len(spin_users)} users_"
                    
                    await query.edit_message_text(
                        spin_text,
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="admin_spin_manager")]]),
                        parse_mode="Markdown"
                    )
            except Exception as e:
                print(f"❌ Error viewing spins: {e}")
                await query.answer(f"❌ Error: {str(e)}", show_alert=True)
        
        elif data == "admin_add_spins_menu":
            # Show user selection for adding spins
            if user_id not in ADMIN_USER_IDS:
                await query.answer("❌ Access denied - Admin only", show_alert=True)
                return
            
            try:
                with get_db_connection() as conn:
                    if not conn:
                        raise Exception("Database connection failed")
                    cursor = conn.cursor()
                    cursor.execute("""
                        SELECT user_id, spin_count
                        FROM user_spins
                        ORDER BY user_id
                    """)
                    spin_users = cursor.fetchall()
                    
                    user_buttons = []
                    for user_spin_id, spin_count in spin_users[:15]:
                        verification_data = user_verification_data.get(user_spin_id, {})
                        first_name = verification_data.get('first_name', f'User_{user_spin_id}')
                        user_buttons.append([InlineKeyboardButton(
                            f"{first_name} ({user_spin_id}) - {spin_count} spins",
                            callback_data=f"add_spins_{user_spin_id}"
                        )])
                    
                    user_buttons.append([InlineKeyboardButton("🔙 Back", callback_data="admin_spin_manager")])
                    
                    await query.edit_message_text(
                        f"➕ **Add Spins to User**\n\n"
                        f"Select a user to add spins:",
                        reply_markup=InlineKeyboardMarkup(user_buttons),
                        parse_mode="Markdown"
                    )
            except Exception as e:
                print(f"❌ Error: {e}")
                await query.answer(f"❌ Error: {str(e)}", show_alert=True)
        
        elif data.startswith("add_spins_"):
            # Handle adding spins to specific user
            if user_id not in ADMIN_USER_IDS:
                await query.answer("❌ Access denied", show_alert=True)
                return
            
            target_user_id = int(data.replace("add_spins_", ""))
            
            # Show spin amount selection
            amount_buttons = [
                [InlineKeyboardButton("+ 1 spin", callback_data=f"confirm_add_{target_user_id}_1")],
                [InlineKeyboardButton("+ 5 spins", callback_data=f"confirm_add_{target_user_id}_5")],
                [InlineKeyboardButton("+ 10 spins", callback_data=f"confirm_add_{target_user_id}_10")],
                [InlineKeyboardButton("+ 20 spins", callback_data=f"confirm_add_{target_user_id}_20")],
                [InlineKeyboardButton("🔙 Back", callback_data="admin_add_spins_menu")]
            ]
            
            verification_data = user_verification_data.get(target_user_id, {})
            first_name = verification_data.get('first_name', f'User_{target_user_id}')
            current_spins = get_user_spin_count(target_user_id)
            
            await query.edit_message_text(
                f"➕ **Add Spins to {first_name}**\n\n"
                f"Current spins: {current_spins}\n\n"
                f"How many spins to add?",
                reply_markup=InlineKeyboardMarkup(amount_buttons),
                parse_mode="Markdown"
            )
        
        elif data.startswith("confirm_add_"):
            # Confirm and add spins
            if user_id not in ADMIN_USER_IDS:
                await query.answer("❌ Access denied", show_alert=True)
                return
            
            parts = data.replace("confirm_add_", "").split("_")
            target_user_id = int(parts[0])
            amount = int(parts[1])
            
            # Add spins to user
            award_spins(target_user_id, amount, reason="Admin bonus")
            
            verification_data = user_verification_data.get(target_user_id, {})
            first_name = verification_data.get('first_name', f'User_{target_user_id}')
            new_count = get_user_spin_count(target_user_id)
            
            await query.answer(f"✅ Added {amount} spin(s) to {first_name}", show_alert=True)
            await query.edit_message_text(
                f"✅ **Spins Added Successfully**\n\n"
                f"User: {first_name} (ID: {target_user_id})\n"
                f"Added: +{amount} spins\n"
                f"New total: {new_count} spins",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Spin Manager", callback_data="admin_spin_manager")]]),
                parse_mode="Markdown"
            )
            print(f"✅ Admin {user_id} added {amount} spins to user {target_user_id}")
        
        elif data == "admin_remove_spins_menu":
            # Show user selection for removing spins
            if user_id not in ADMIN_USER_IDS:
                await query.answer("❌ Access denied - Admin only", show_alert=True)
                return
            
            try:
                with get_db_connection() as conn:
                    if not conn:
                        raise Exception("Database connection failed")
                    cursor = conn.cursor()
                    cursor.execute("""
                        SELECT user_id, spin_count
                        FROM user_spins
                        WHERE spin_count > 0
                        ORDER BY spin_count DESC
                    """)
                    spin_users = cursor.fetchall()
                    
                    if not spin_users:
                        await query.edit_message_text(
                            f"📭 **No Users with Spins**\n\n"
                            f"No users currently have spins to remove.",
                            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="admin_spin_manager")]]),
                            parse_mode="Markdown"
                        )
                        return
                    
                    user_buttons = []
                    for user_spin_id, spin_count in spin_users[:15]:
                        verification_data = user_verification_data.get(user_spin_id, {})
                        first_name = verification_data.get('first_name', f'User_{user_spin_id}')
                        user_buttons.append([InlineKeyboardButton(
                            f"{first_name} ({user_spin_id}) - {spin_count} spins",
                            callback_data=f"remove_spins_{user_spin_id}"
                        )])
                    
                    user_buttons.append([InlineKeyboardButton("🔙 Back", callback_data="admin_spin_manager")])
                    
                    await query.edit_message_text(
                        f"➖ **Remove Spins from User**\n\n"
                        f"Select a user to remove spins:",
                        reply_markup=InlineKeyboardMarkup(user_buttons),
                        parse_mode="Markdown"
                    )
            except Exception as e:
                print(f"❌ Error: {e}")
                await query.answer(f"❌ Error: {str(e)}", show_alert=True)
        
        elif data.startswith("remove_spins_"):
            # Handle removing spins from specific user
            if user_id not in ADMIN_USER_IDS:
                await query.answer("❌ Access denied", show_alert=True)
                return
            
            target_user_id = int(data.replace("remove_spins_", ""))
            current_spins = get_user_spin_count(target_user_id)
            
            # Show spin amount selection
            amount_buttons = []
            if current_spins >= 1:
                amount_buttons.append([InlineKeyboardButton("- 1 spin", callback_data=f"confirm_remove_{target_user_id}_1")])
            if current_spins >= 5:
                amount_buttons.append([InlineKeyboardButton("- 5 spins", callback_data=f"confirm_remove_{target_user_id}_5")])
            if current_spins >= 10:
                amount_buttons.append([InlineKeyboardButton("- 10 spins", callback_data=f"confirm_remove_{target_user_id}_10")])
            if current_spins > 0:
                amount_buttons.append([InlineKeyboardButton(f"- ALL ({current_spins} spins)", callback_data=f"confirm_remove_{target_user_id}_{current_spins}")])
            amount_buttons.append([InlineKeyboardButton("🔙 Back", callback_data="admin_remove_spins_menu")])
            
            verification_data = user_verification_data.get(target_user_id, {})
            first_name = verification_data.get('first_name', f'User_{target_user_id}')
            
            await query.edit_message_text(
                f"➖ **Remove Spins from {first_name}**\n\n"
                f"Current spins: {current_spins}\n\n"
                f"How many spins to remove?",
                reply_markup=InlineKeyboardMarkup(amount_buttons),
                parse_mode="Markdown"
            )
        
        elif data.startswith("confirm_remove_"):
            # Confirm and remove spins
            if user_id not in ADMIN_USER_IDS:
                await query.answer("❌ Access denied", show_alert=True)
                return
            
            parts = data.replace("confirm_remove_", "").split("_")
            target_user_id = int(parts[0])
            amount = int(parts[1])
            
            # Remove spins from user
            try:
                with get_db_connection() as conn:
                    if not conn:
                        raise Exception("Database connection failed")
                    cursor = conn.cursor()
                    cursor.execute("""
                        UPDATE user_spins
                        SET spin_count = GREATEST(0, spin_count - %s)
                        WHERE user_id = %s
                    """, (amount, target_user_id))
                    conn.commit()
                    
                    verification_data = user_verification_data.get(target_user_id, {})
                    first_name = verification_data.get('first_name', f'User_{target_user_id}')
                    new_count = get_user_spin_count(target_user_id)
                    
                    await query.answer(f"✅ Removed {amount} spin(s) from {first_name}", show_alert=True)
                    await query.edit_message_text(
                        f"✅ **Spins Removed Successfully**\n\n"
                        f"User: {first_name} (ID: {target_user_id})\n"
                        f"Removed: -{amount} spins\n"
                        f"New total: {new_count} spins",
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Spin Manager", callback_data="admin_spin_manager")]]),
                        parse_mode="Markdown"
                    )
                    print(f"✅ Admin {user_id} removed {amount} spins from user {target_user_id}")
            except Exception as e:
                print(f"❌ Error removing spins: {e}")
                await query.answer(f"❌ Error: {str(e)}", show_alert=True)
        
        elif data == "admin_reset_cooldown_menu":
            # Show user selection for cooldown reset
            if user_id not in ADMIN_USER_IDS:
                await query.answer("❌ Access denied - Admin only", show_alert=True)
                return
            
            try:
                with get_db_connection() as conn:
                    if not conn:
                        raise Exception("Database connection failed")
                    cursor = conn.cursor()
                    cursor.execute("""
                        SELECT user_id, spin_count, last_spin_time
                        FROM user_spins
                        WHERE last_spin_time IS NOT NULL
                        ORDER BY last_spin_time DESC
                    """)
                    spin_users = cursor.fetchall()
                    
                    if not spin_users:
                        await query.edit_message_text(
                            f"📭 **No Users on Cooldown**\n\n"
                            f"No users have spin cooldowns to reset.",
                            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="admin_spin_manager")]]),
                            parse_mode="Markdown"
                        )
                        return
                    
                    user_buttons = []
                    for user_spin_id, spin_count, last_spin in spin_users[:15]:
                        verification_data = user_verification_data.get(user_spin_id, {})
                        first_name = verification_data.get('first_name', f'User_{user_spin_id}')
                        
                        # Check cooldown status
                        try:
                            last_spin_dt = datetime.fromisoformat(last_spin)
                            time_since = datetime.now() - last_spin_dt
                            if time_since.total_seconds() < 86400:
                                hours_left = 24 - (time_since.total_seconds() / 3600)
                                status = f"⏳ {hours_left:.1f}h"
                            else:
                                status = "✅ Ready"
                        except:
                            status = "?"
                        
                        user_buttons.append([InlineKeyboardButton(
                            f"{first_name} - {status}",
                            callback_data=f"reset_cooldown_{user_spin_id}"
                        )])
                    
                    user_buttons.append([InlineKeyboardButton("🔙 Back", callback_data="admin_spin_manager")])
                    
                    await query.edit_message_text(
                        f"🔄 **Reset User Cooldown**\n\n"
                        f"Select a user to reset their 24hr cooldown:",
                        reply_markup=InlineKeyboardMarkup(user_buttons),
                        parse_mode="Markdown"
                    )
            except Exception as e:
                print(f"❌ Error: {e}")
                await query.answer(f"❌ Error: {str(e)}", show_alert=True)
        
        elif data.startswith("reset_cooldown_"):
            # Confirm and reset cooldown
            print(f"🔄 DEBUG: reset_cooldown handler triggered for user {user_id}, callback_data: '{data}'")
            
            if user_id not in ADMIN_USER_IDS:
                print(f"🔄 DEBUG: Access denied - user {user_id} not in ADMIN_USER_IDS")
                await query.answer("❌ Access denied", show_alert=True)
                return
            
            print(f"🔄 DEBUG: Admin access confirmed for user {user_id}")
            
            target_user_id = int(data.replace("reset_cooldown_", ""))
            print(f"🔄 DEBUG: Extracted target_user_id: {target_user_id}")
            
            # Reset cooldown by setting last_spin_time to NULL or very old date
            try:
                print(f"🔄 DEBUG: Attempting to get database connection...")
                with get_db_connection() as conn:
                    if not conn:
                        raise Exception("Database connection failed")
                    print(f"🔄 DEBUG: Database connection successful")
                    
                    cursor = conn.cursor()
                    print(f"🔄 DEBUG: Executing UPDATE query to reset cooldown for user {target_user_id}")
                    cursor.execute("""
                        UPDATE user_spins
                        SET last_spin_time = NULL
                        WHERE user_id = %s
                    """, (target_user_id,))
                    affected_rows = cursor.rowcount
                    print(f"🔄 DEBUG: UPDATE query executed, affected {affected_rows} rows")
                    
                    conn.commit()
                    print(f"🔄 DEBUG: Database commit successful")
                    
                    verification_data = user_verification_data.get(target_user_id, {})
                    first_name = verification_data.get('first_name', f'User_{target_user_id}')
                    spin_count = get_user_spin_count(target_user_id)
                    print(f"🔄 DEBUG: Retrieved user info - name: {first_name}, spin_count: {spin_count}")
                    
                    print(f"🔄 DEBUG: Sending answer popup to admin")
                    await query.answer(f"✅ Cooldown reset for {first_name}", show_alert=True)
                    
                    print(f"🔄 DEBUG: Editing message with success confirmation")
                    await query.edit_message_text(
                        f"✅ **Cooldown Reset Successfully**\n\n"
                        f"User: {first_name} (ID: {target_user_id})\n"
                        f"Current spins: {spin_count}\n\n"
                        f"They can now spin immediately!",
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Spin Manager", callback_data="admin_spin_manager")]]),
                        parse_mode="Markdown"
                    )
                    print(f"✅ Admin {user_id} reset cooldown for user {target_user_id} - COMPLETE")
            except Exception as e:
                print(f"❌ ERROR resetting cooldown: {type(e).__name__}: {str(e)}")
                import traceback
                traceback.print_exc()
                await query.answer(f"❌ Error: {str(e)}", show_alert=True)
        
        elif data == "admin_template_manager":
            # Show template management interface
            template_buttons = [
                [InlineKeyboardButton("➕ Create Template", callback_data="admin_create_combo_template")],
                [InlineKeyboardButton("✏️ Edit Templates", callback_data="admin_edit_combo_templates")],
                [InlineKeyboardButton("🔄 Enable/Disable", callback_data="admin_toggle_combo_templates")],
                [InlineKeyboardButton("🗑️ Delete Template", callback_data="admin_delete_combo_templates")],
                [InlineKeyboardButton("🔙 Back", callback_data="admin_combo_manager")]
            ]
            
            await query.edit_message_text(
                f"🎯 **Template Manager**\n\n"
                f"Create dynamic combo templates with:\n"
                f"• 2-3 product categories\n"
                f"• Custom discount amount (1-99)\n"
                f"• Enable/disable control\n\n"
                f"**Choose an action:**",
                reply_markup=InlineKeyboardMarkup(template_buttons),
                parse_mode="Markdown"
            )
            
        elif data == "admin_view_templates":
            # Show all combo templates with details
            if not combo_templates:
                await query.edit_message_text(
                    f"📭 **No Combo Templates**\n\n"
                    f"Create your first template to enable dynamic combos!\n\n"
                    f"Templates allow customers to create custom combos with automatic discounts.",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("➕ Create First Template", callback_data="admin_create_combo_template")], [InlineKeyboardButton("🔙 Back", callback_data="admin_combo_manager")]]),
                    parse_mode="Markdown"
                )
                return
                
            template_text = f"🎯 **Combo Templates ({len(combo_templates)})**\n\n"
            for i, template in enumerate(combo_templates):
                status = "✅ Enabled" if template.get('enabled', True) else "❌ Disabled"
                categories = " + ".join(template.get('categories', ['Unknown']))
                template_text += f"**{template.get('name', 'Unnamed Template')}**\n"
                template_text += f"📝 {template.get('description', 'No description')}\n"
                template_text += f"🏷️ Categories: {categories}\n"
                template_text += f"💰 Discount: ${template.get('discount_amount', 0)}\n"
                template_text += f"📊 Products: {template.get('min_products', 2)}-{template.get('max_products', 3)}\n"
                template_text += f"🔘 Status: {status}\n"
                template_text += f"🆔 ID: {i}\n\n"
            
            await query.edit_message_text(
                template_text,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="admin_combo_manager")]]),
                parse_mode="Markdown"
            )
            
            
        elif data == "admin_create_combo_template":
            # NEW: Start interactive template creation
            user_id = query.from_user.id
            
            # Initialize template creation session
            combo_template_sessions[user_id] = {
                'step': 'name',
                'template_data': {
                    'name': '',
                    'description': '',
                    'categories': [],
                    'discount_amount': 15,
                    'min_products': 2,
                    'max_products': 2,
                    'enabled': True,
                    'created_by': user_id,
                    'created_date': datetime.now().strftime('%Y-%m-%d')
                }
            }
            
            await query.edit_message_text(
                f"🎯 **Create Combo Template - Step 1/4**\n\n"
                f"**Template Name:**\n"
                f"Enter a name for this template\n"
                f"(e.g., \"Flower + Cart Deal\", \"Weekend Mix\")\n\n"
                f"💡 **Tip:** Choose a name that describes the product combination\n\n"
                f"Type your template name:",
                parse_mode="Markdown"
            )
            
        elif data == "admin_edit_combo_templates":
            # Show templates for editing
            if not combo_templates:
                await query.edit_message_text(
                    f"📭 **No Templates to Edit**\n\n"
                    f"Create a template first!",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("➕ Create Template", callback_data="admin_create_combo_template")], [InlineKeyboardButton("🔙 Back", callback_data="admin_template_manager")]]),
                    parse_mode="Markdown"
                )
                return
                
            edit_buttons = []
            for i, template in enumerate(combo_templates):
                status = "✅" if template.get('enabled', True) else "❌"
                edit_buttons.append([InlineKeyboardButton(f"{status} {template['name']} (${template['discount_amount']} off)", callback_data=f"edit_template_{i}")])
            
            edit_buttons.append([InlineKeyboardButton("🔙 Back", callback_data="admin_template_manager")])
            
            await query.edit_message_text(
                f"✏️ **Edit Templates**\n\n"
                f"Select a template to modify:",
                reply_markup=InlineKeyboardMarkup(edit_buttons),
                parse_mode="Markdown"
            )
            
        elif data == "admin_toggle_combo_templates":
            # Show templates for enabling/disabling
            if not combo_templates:
                await query.edit_message_text(
                    f"📭 **No Templates Found**\n\n"
                    f"Create a template first!",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("➕ Create Template", callback_data="admin_create_combo_template")], [InlineKeyboardButton("🔙 Back", callback_data="admin_template_manager")]]),
                    parse_mode="Markdown"
                )
                return
                
            toggle_buttons = []
            for i, template in enumerate(combo_templates):
                current_status = "✅ Enabled" if template.get('enabled', True) else "❌ Disabled"
                toggle_action = "Disable" if template.get('enabled', True) else "Enable"
                toggle_buttons.append([InlineKeyboardButton(f"{current_status} {template['name']}", callback_data=f"toggle_template_{i}")])
            
            toggle_buttons.append([InlineKeyboardButton("🔙 Back", callback_data="admin_template_manager")])
            
            await query.edit_message_text(
                f"🔄 **Enable/Disable Templates**\n\n"
                f"Click to toggle template status:",
                reply_markup=InlineKeyboardMarkup(toggle_buttons),
                parse_mode="Markdown"
            )
            
        elif data == "admin_delete_combo_templates":
            # Show templates for deletion
            if not combo_templates:
                await query.edit_message_text(
                    f"📭 **No Templates to Delete**\n\n"
                    f"All clear!",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="admin_template_manager")]]),
                    parse_mode="Markdown"
                )
                return
                
            delete_buttons = []
            for i, template in enumerate(combo_templates):
                status = "✅" if template.get('enabled', True) else "❌"
                delete_buttons.append([InlineKeyboardButton(f"🗑️ {status} {template['name']}", callback_data=f"delete_template_{i}")])
            
            delete_buttons.append([InlineKeyboardButton("🔙 Back", callback_data="admin_template_manager")])
            
            await query.edit_message_text(
                f"🗑️ **Delete Templates**\n\n"
                f"⚠️ **Warning:** This action cannot be undone!\n\n"
                f"Select a template to delete:",
                reply_markup=InlineKeyboardMarkup(delete_buttons),
                parse_mode="Markdown"
            )

            
        elif data == "admin_main":
            # Return to main admin panel
            await admin_panel_command(query, context)
            return
        
        # =================== MAIN MENU SETTINGS HANDLERS ===================
        elif data == "admin_main_menu_settings":
            # Show main menu customization options
            menu_settings_buttons = [
                [InlineKeyboardButton("🖼️ Menu Aesthetics", callback_data="admin_menu_aesthetics")],
                [InlineKeyboardButton("📋 Message Board", callback_data="admin_message_board")],
                [InlineKeyboardButton("🔙 Back to Panel", callback_data="admin_main")]
            ]
            
            await query.edit_message_text(
                f"📋 **MAIN MENU SETTINGS**\n\n"
                f"**Customize how your customers see the main menu:**\n\n"
                f"🖼️ **Menu Aesthetics** - Add images/GIFs to the menu\n"
                f"📋 **Message Board** - Display daily announcements\n\n"
                f"Select an option:",
                reply_markup=InlineKeyboardMarkup(menu_settings_buttons),
                parse_mode="Markdown"
            )
        
        # =================== MENU AESTHETICS HANDLERS ===================
        elif data == "admin_menu_aesthetics":
            # Show menu aesthetics management
            current_image = menu_image_url if menu_image_url else "❌ None set"
            
            aesthetics_buttons = [
                [InlineKeyboardButton("🖼️ Set Menu Image", callback_data="admin_menu_set_image")],
                [InlineKeyboardButton("🗑️ Remove Menu Image", callback_data="admin_menu_remove_image")],
                [InlineKeyboardButton("👀 Preview Current Menu", callback_data="admin_menu_preview")],
                [InlineKeyboardButton("🔙 Back to Main Menu Settings", callback_data="admin_main_menu_settings")]
            ]
            
            await query.edit_message_text(
                f"🖼️ **MENU AESTHETICS MANAGER**\n\n"
                f"📸 **Current Image:** {current_image}\n\n"
                f"**Options:**\n"
                f"• Set a custom image/GIF for the main menu\n"
                f"• Remove current image to use text-only menu\n"
                f"• Preview how the menu looks to customers\n\n"
                f"💡 **Tip:** Use high-quality images that represent your brand!",
                reply_markup=InlineKeyboardMarkup(aesthetics_buttons),
                parse_mode="Markdown"
            )
            
        elif data == "admin_menu_set_image":
            await query.answer()
            
            # Clear any conflicting product creation state
            if user_id in product_creation_sessions:
                del product_creation_sessions[user_id]
                print(f"🧹 Cleared product creation session for user {user_id} before menu upload")
            
            # Set menu media upload state
            context.user_data['awaiting_menu_media'] = True
            print(f"✅ Menu media upload state set for user {user_id}")
            
            await query.edit_message_text(
                "🖼️ **Upload Menu Media**\n\n"
                "Please send me a photo, GIF, or video to use for the main menu.\n\n"
                "💡 **Supported formats:**\n"
                "• 📸 **Photos** - JPG, PNG images\n"
                "• 🎬 **GIFs** - Animated GIFs\n"
                "• 🎥 **Videos** - MP4 videos\n\n"
                "Just upload your file directly to this chat...",
                parse_mode="Markdown"
            )
            
        elif data == "admin_menu_remove_image":
            # Remove both new media and legacy URL
            menu_media = None
            menu_image_url = None
            save_bot_data()
            
            await query.edit_message_text(
                "✅ **Menu Media Removed**\n\n"
                "The main menu will now use text-only display.\n\n"
                "Customers will see the standard text menu when they use `/menu`.",
                parse_mode="Markdown"
            )
            
        elif data == "admin_menu_preview":
            # Show admin what the current menu looks like
            user_region = user_regions.get(user_id, "Admin Preview")
            
            # Create preview message
            current_region = bot.location.current_serving_region if bot.location.current_serving_region != "Not Set" else "North Philly"
            regional_banner = f"📍 **CURRENTLY SERVING: {current_region.upper()}**\n👤 **Your Region: {user_region}**"
            
            # Add shop status banner
            if not is_shop_open:
                regional_banner += "\n\n🔴🔴🔴 *SHOP TEMPORARILY CLOSED* 🔴🔴🔴\n🔍 Browse only - ordering disabled"
            
            # Add fire sale banner if active
            if is_sale_active:
                regional_banner += "\n\n🔥🔥*FIRE SALE ACTIVE*🔥🔥\n🔥🔥*FOR ALL ITEMS* 🏷️🔥🔥"
                
            menu_message = f"{regional_banner}\n\n"
            
            # Add daily announcement if active
            if daily_announcements.get('enabled', False):
                announcement_msg = daily_announcements.get('message', '')
                menu_message += f"📢 *DAILY ANNOUNCEMENT*\n{announcement_msg}\n\n"
            
            menu_message += "🏪 *TTK Menu - Main Menu*"
            
            # Show preview with media using new file upload system or legacy URL
            preview_caption = f"🖼️ **MENU PREVIEW** (Admin View)\n\n{menu_message}"
            media_sent = False
            
            # Try new file upload system first
            if menu_media:
                try:
                    await query.delete_message()
                    file_id = menu_media['file_id']
                    media_type = menu_media['type']
                    
                    # Send preview using appropriate method based on type
                    if media_type == "photo":
                        await context.bot.send_photo(
                            chat_id=query.message.chat_id,
                            photo=file_id,
                            caption=preview_caption,
                            parse_mode="Markdown"
                        )
                    elif media_type == "animation":
                        await context.bot.send_animation(
                            chat_id=query.message.chat_id,
                            animation=file_id,
                            caption=preview_caption,
                            parse_mode="Markdown"
                        )
                    elif media_type == "video":
                        await context.bot.send_video(
                            chat_id=query.message.chat_id,
                            video=file_id,
                            caption=preview_caption,
                            parse_mode="Markdown"
                        )
                    
                    media_sent = True
                    print(f"✅ Menu preview {media_type} sent successfully")
                    
                except Exception as e:
                    print(f"⚠️ Failed to send preview media (file_id): {e}")
                    # Will fall back to legacy URL or text-only
            
            # Fallback to legacy URL system
            if not media_sent and menu_image_url:
                try:
                    await query.delete_message()
                    await context.bot.send_photo(
                        chat_id=query.message.chat_id,
                        photo=menu_image_url,
                        caption=preview_caption,
                        parse_mode="Markdown"
                    )
                    media_sent = True
                    print(f"✅ Menu preview sent using legacy URL")
                except Exception as e:
                    print(f"⚠️ Failed to send preview image (URL): {e}")
                    # Will fall back to text-only
            
            # Final fallback: text-only preview
            if not media_sent:
                await query.edit_message_text(
                    f"📝 **MENU PREVIEW** (Text-Only)\n\n{menu_message}",
                    parse_mode="Markdown"
                )
        
        # =================== MESSAGE BOARD HANDLERS ===================
        elif data == "admin_message_board":
            # Show message board management
            announcement_status = "✅ ACTIVE" if daily_announcements.get('enabled', False) else "❌ INACTIVE"
            current_msg = daily_announcements.get('message', 'None set') if daily_announcements.get('enabled', False) else "None set"
            
            board_buttons = [
                [InlineKeyboardButton("📝 Set Announcement", callback_data="admin_board_set_announcement")],
                [InlineKeyboardButton("👀 View Current", callback_data="admin_board_view_announcement")],
                [InlineKeyboardButton("🗑️ Remove Announcement", callback_data="admin_board_remove_announcement")],
                [InlineKeyboardButton("🔙 Back to Main Menu Settings", callback_data="admin_main_menu_settings")]
            ]
            
            await query.edit_message_text(
                f"📋 **MESSAGE BOARD MANAGER**\n\n"
                f"📢 **Status:** {announcement_status}\n"
                f"💬 **Current Message:** {current_msg[:50]}{'...' if len(current_msg) > 50 else ''}\n\n"
                f"**Options:**\n"
                f"• Set daily announcements for all customers\n"
                f"• View the current active announcement\n"
                f"• Remove announcements when no longer needed\n\n"
                f"💡 **Perfect for:** Daily specials, important updates, business hours",
                reply_markup=InlineKeyboardMarkup(board_buttons),
                parse_mode="Markdown"
            )
            
        elif data == "admin_board_set_announcement":
            await query.edit_message_text(
                "📝 **Set Daily Announcement**\n\n"
                "Type your announcement message that will appear at the top of the main menu for all customers.\n\n"
                "💡 **Examples:**\n"
                "• Daily specials and promotions\n"
                "• Important business updates\n"
                "• Holiday hours or closures\n"
                "• New product announcements\n\n"
                "Type your announcement in the chat...",
                parse_mode="Markdown"
            )
            context.user_data['awaiting_announcement'] = True
            
        elif data == "admin_board_view_announcement":
            if daily_announcements.get('enabled', False):
                current_msg = daily_announcements.get('message', '')
                await query.edit_message_text(
                    f"👀 **Current Announcement**\n\n"
                    f"📢 **DAILY ANNOUNCEMENT**\n{current_msg}\n\n"
                    f"This message appears in the main menu for all customers.",
                    parse_mode="Markdown"
                )
            else:
                await query.edit_message_text(
                    "❌ **No Active Announcement**\n\n"
                    "There is currently no daily announcement set.\n\n"
                    "Use the 'Set Announcement' button to create one.",
                    parse_mode="Markdown"
                )
                
        elif data == "admin_board_remove_announcement":
            daily_announcements = {'enabled': False, 'message': ''}
            save_bot_data()
            
            await query.edit_message_text(
                "✅ **Announcement Removed**\n\n"
                "The daily announcement has been removed from the main menu.\n\n"
                "Customers will no longer see the announcement banner.",
                parse_mode="Markdown"
            )
        
        # =================== ADMIN MANAGEMENT HANDLERS ===================
        elif data == "admin_manage_admins":
            # Owner-only check
            if user_id != OWNER_USER_ID:
                await query.answer("⛔ Owner access only", show_alert=True)
                return
            
            # Get all admins
            admins = get_admin_details()
            
            admin_list = "👥 **ADMIN MANAGEMENT**\n\n"
            admin_list += f"**Total Admins:** {len(admins)}\n\n"
            
            for admin_info in admins:
                admin_id = admin_info['user_id']
                is_owner = admin_info['is_owner']
                added_at = admin_info['added_at'].strftime('%Y-%m-%d')
                
                # Get user name if possible
                try:
                    user_info = await context.bot.get_chat(admin_id)
                    admin_name = user_info.first_name or f"User {admin_id}"
                except:
                    admin_name = f"User {admin_id}"
                
                if is_owner:
                    admin_list += f"👑 **{admin_name}** (Owner)\n"
                    admin_list += f"   └ ID: `{admin_id}`\n"
                    admin_list += f"   └ Cannot be removed\n\n"
                else:
                    admin_list += f"👤 **{admin_name}**\n"
                    admin_list += f"   └ ID: `{admin_id}`\n"
                    admin_list += f"   └ Added: {added_at}\n\n"
            
            # Buttons
            manage_buttons = [
                [InlineKeyboardButton("➕ Add Admin", callback_data="admin_add_prompt")],
                [InlineKeyboardButton("❌ Remove Admin", callback_data="admin_remove_list")],
                [InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_main")]
            ]
            
            await query.edit_message_text(
                admin_list,
                reply_markup=InlineKeyboardMarkup(manage_buttons),
                parse_mode="Markdown"
            )
        
        elif data == "admin_add_prompt":
            if user_id != OWNER_USER_ID:
                await query.answer("⛔ Owner access only", show_alert=True)
                return
            
            await query.edit_message_text(
                "➕ **Add New Admin**\n\n"
                "To add a new admin, you need their Telegram user ID.\n\n"
                "**How to get user ID:**\n"
                "1. Forward a message from them to @userinfobot\n"
                "2. Copy the user ID number\n\n"
                "**Type the user ID in the chat:**",
                parse_mode="Markdown"
            )
            context.user_data['awaiting_admin_add'] = True
        
        elif data == "admin_remove_list":
            if user_id != OWNER_USER_ID:
                await query.answer("⛔ Owner access only", show_alert=True)
                return
            
            # Get all admins except owner
            admins = get_admin_details()
            removable = [a for a in admins if not a['is_owner']]
            
            if not removable:
                await query.answer("No removable admins (owner cannot be removed)", show_alert=True)
                return
            
            # Create buttons for each removable admin
            remove_buttons = []
            for admin_info in removable:
                admin_id = admin_info['user_id']
                try:
                    user_info = await context.bot.get_chat(admin_id)
                    admin_name = user_info.first_name or f"User {admin_id}"
                except:
                    admin_name = f"User {admin_id}"
                
                remove_buttons.append([
                    InlineKeyboardButton(
                        f"❌ Remove {admin_name} ({admin_id})", 
                        callback_data=f"admin_remove_confirm_{admin_id}"
                    )
                ])
            
            remove_buttons.append([InlineKeyboardButton("🔙 Back", callback_data="admin_manage_admins")])
            
            await query.edit_message_text(
                "❌ **Remove Admin**\n\nSelect admin to remove:",
                reply_markup=InlineKeyboardMarkup(remove_buttons),
                parse_mode="Markdown"
            )
        
        elif data.startswith("admin_remove_confirm_"):
            if user_id != OWNER_USER_ID:
                await query.answer("⛔ Owner access only", show_alert=True)
                return
            
            admin_id_to_remove = int(data.replace("admin_remove_confirm_", ""))
            
            # Remove from database
            success = remove_admin(admin_id_to_remove)
            
            if success:
                # Update in-memory list (modify in-place to preserve references)
                ADMIN_USER_IDS.clear()
                ADMIN_USER_IDS.extend(get_all_admins())
                
                await query.answer("✅ Admin removed successfully", show_alert=True)
                # Return to admin management screen
                await query.edit_message_text(
                    "Processing...",
                    parse_mode="Markdown"
                )
                # Simulate callback to refresh
                query.data = "admin_manage_admins"
                await handle_admin_callbacks(update, context)
            else:
                await query.answer("❌ Failed to remove admin", show_alert=True)
        
        elif data == "admin_close":
            await query.edit_message_text("✅ Admin panel closed.")

    async def handle_order_quick_actions(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle quick action buttons from order notifications"""
        query = update.callback_query
        if query is None:
            return
        
        await query.answer()
        print(f"⚡ ORDER HANDLER: Processing callback '{query.data}'")  # Debug
        
        user_id = query.from_user.id
    
        
        if user_id not in ADMIN_USER_IDS:
            await query.edit_message_reply_markup(reply_markup=None)
            return
        
        data = query.data
        
        if data.startswith("alert_onway_"):
            # Check for recent alert cooldown to prevent duplicates
            current_time = datetime.now()
            cooldown_key = f"{data}_{user_id}"
            
            if cooldown_key in alert_cooldowns:
                time_since_last = (current_time - alert_cooldowns[cooldown_key]).total_seconds()
                if time_since_last < 10:  # 10 second cooldown
                    await query.answer("⏳ Please wait before sending another alert")
                    return
            
            alert_cooldowns[cooldown_key] = current_time
            
            # Extract region and order ID
            parts = data.replace("alert_onway_", "").rsplit("_", 1)
            region = parts[0] if len(parts) > 1 else parts[0]
            order_id = parts[1] if len(parts) > 1 else "unknown"
            
            # Send "on the way" alert to all users in that region
            notification_count = 0
            muted_count = 0
            
            for user_id_notify, reg in user_regions.items():
                if reg == region:
                    # Check if user is muted
                    if is_user_muted(user_id_notify):
                        muted_count += 1
                        print(f"🔕 Skipping on-way alert to user {user_id_notify} - currently muted")
                        continue
                    
                    try:
                        await context.bot.send_message(
                            chat_id=user_id_notify,
                            text=f"🚗 **We're on the way to {region}!**\n\nShop is mobile and heading to your area.\n\n💯 Thanks for choosing TTK!",
                            parse_mode="Markdown"
                        )
                        notification_count += 1
                    except Exception as e:
                        print(f"⚠️ Failed to send on-way alert to user {user_id_notify}: {e}")
            
            # Add checkmark to the button text to show action was taken
            current_markup = query.message.reply_markup
            if current_markup and current_markup.inline_keyboard:
                new_keyboard = []
                for row in current_markup.inline_keyboard:
                    new_row = []
                    for button in row:
                        if button.callback_data == data:  # This is the clicked button
                            # Add checkmark if not already present
                            if not button.text.startswith("✅"):
                                new_text = f"✅ {button.text}"
                                new_button = InlineKeyboardButton(new_text, callback_data=button.callback_data)
                                new_row.append(new_button)
                            else:
                                new_row.append(button)  # Already has checkmark
                        else:
                            new_row.append(button)  # Keep other buttons unchanged
                    new_keyboard.append(new_row)
                
                await query.edit_message_reply_markup(
                    reply_markup=InlineKeyboardMarkup(new_keyboard)
                )
            
        elif data.startswith("alert_custom_"):
            # Check for recent alert cooldown to prevent duplicates
            current_time = datetime.now()
            cooldown_key = f"{data}_{user_id}"
            
            if cooldown_key in alert_cooldowns:
                time_since_last = (current_time - alert_cooldowns[cooldown_key]).total_seconds()
                if time_since_last < 10:  # 10 second cooldown
                    await query.answer("⏳ Please wait before sending another alert")
                    return
            
            alert_cooldowns[cooldown_key] = current_time
            
            # Extract region and order ID
            parts = data.replace("alert_custom_", "").rsplit("_", 1)
            region = parts[0] if len(parts) > 1 else parts[0]
            order_id = parts[1] if len(parts) > 1 else "unknown"
            
            # Store region info for custom message handler
            custom_alert_state[user_id] = {
                'region': region,
                'order_id': order_id,
                'original_message_id': query.message.message_id,
                'original_text': query.message.text
            }
            
            # Prompt admin to enter custom message
            await context.bot.send_message(
                chat_id=user_id,
                text=f"💬 **Custom Region Alert for {region}**\n\nType your custom message to send to all users in the {region} region.\n\n_Example: \"Shop is running 10 minutes late but still heading your way!\"_\n\n✏️ Send your message:",
                parse_mode="Markdown"
            )
            
            await query.answer("✅ Custom message prompt sent - type your message!")
            
            # Add checkmark to the button text to show action was taken
            current_markup = query.message.reply_markup
            if current_markup and current_markup.inline_keyboard:
                new_keyboard = []
                for row in current_markup.inline_keyboard:
                    new_row = []
                    for button in row:
                        if button.callback_data == data:  # This is the clicked button
                            # Add checkmark if not already present
                            if not button.text.startswith("✅"):
                                new_text = f"✅ {button.text}"
                                new_button = InlineKeyboardButton(new_text, callback_data=button.callback_data)
                                new_row.append(new_button)
                            else:
                                new_row.append(button)  # Already has checkmark
                        else:
                            new_row.append(button)  # Keep other buttons unchanged
                    new_keyboard.append(new_row)
                
                await query.edit_message_reply_markup(
                    reply_markup=InlineKeyboardMarkup(new_keyboard)
                )
            
        elif data.startswith("alert_general_"):
            # Extract region
            region = data.replace("alert_general_", "")
            
            # Send general region update
            notification_count = 0
            muted_count = 0
            for user_id_notify, reg in user_regions.items():
                if reg == region:
                    # Check if user is muted
                    if is_user_muted(user_id_notify):
                        muted_count += 1
                        print(f"🔕 Skipping general alert to user {user_id_notify} - currently muted")
                        continue
                    
                    try:
                        await context.bot.send_message(
                            chat_id=user_id_notify,
                            text=f"📢 **Update for {region}!**\n\nGeneral announcement for your region. Check /menu for more info!\n\n🌟 Stay tuned!",
                            parse_mode="Markdown"
                        )
                        notification_count += 1
                    except Exception as e:
                        print(f"⚠️ Failed to send general alert to user {user_id_notify}: {e}")
            
            # Update the message to show action was taken
            result_text = f"\n\n✅ **REGION UPDATE sent to {notification_count} users in {region}!**"
            if muted_count > 0:
                result_text += f"\n🔕 ({muted_count} users skipped - notifications muted)"
            
            await query.edit_message_text(
                query.message.text + result_text,
                parse_mode="Markdown"
            )
            
        elif data.startswith("order_msg_") or data.startswith("msg_"):
            # Check for recent alert cooldown to prevent duplicates
            current_time = datetime.now()
            cooldown_key = f"{data}_{user_id}"
            
            if cooldown_key in alert_cooldowns:
                time_since_last = (current_time - alert_cooldowns[cooldown_key]).total_seconds()
                if time_since_last < 10:  # 10 second cooldown
                    await query.answer("⏳ Please wait before sending another alert")
                    return
            
            alert_cooldowns[cooldown_key] = current_time
            
            # Handle specific message sending from admin notifications
            if data.startswith("order_msg_"):
                callback_data = data.replace("order_msg_", "")
            else:
                callback_data = data.replace("msg_", "")
            
            parts = callback_data.split("_", 1)
            region = parts[0]
            message_type = parts[1] if len(parts) > 1 else "general"
            
            # Define messages for different types
            messages = {
                "heading": "🚛 **Shop might be heading your way!**\n\n📍 Place your order NOW to lock in your region for our route!\n\n🚨 Don't miss out - we might not make the trip without enough orders.",
                "mobile_here": "🚛 **Shop is mobile and in your area!**\n\n⏰ Won't be here long - get your orders in quick!\n\n📱 Check /menu for available products.",
                "mobile_coming": "🚛 **Shop is mobile and heading your way!**\n\n🚗 We're en route to your area with fresh products.\n\n📱 Check /menu to see what's available.",
                "onway": "🚗 **We're on the way to {region}!**\n\nExpected delivery within the next 30-45 minutes. We'll message you when we're close.\n\n💯 Thanks for choosing TTK!",
                "ready": "🏃‍♂️ **Getting ready for {region}!**\n\nWe're preparing your orders now. Expect us to be on the way within the next 15-20 minutes.\n\n🔥 Fresh products coming your way!",
                "general": "🚗 **Shop Heading Your Way!**\n\nWe're heading to deliver an order near your area - check /menu if you need anything!\n\n⚡ **Order now for faster ETA times and lower minimum order amounts.** If we're further out when you order, there's a chance we can't make it to you if your order doesn't hit the required minimum amount."
            }
            
            message_text = messages.get(message_type, messages["general"])
            # Replace {region} placeholder if present
            message_text = message_text.replace("{region}", region)
            
            # Send to users in region (regional alerts respect mute settings)
            notification_count = 0
            muted_count = 0
            
            for user_id_notify, reg in user_regions.items():
                if reg == region:
                    if is_user_muted(user_id_notify):
                        muted_count += 1
                        print(f"🔕 Skipping {message_type} message to user {user_id_notify} - muted")
                        continue
                    
                    try:
                        await context.bot.send_message(
                            chat_id=user_id_notify,
                            text=message_text,
                            parse_mode="Markdown"
                        )
                        notification_count += 1
                    except Exception as e:
                        print(f"⚠️ Failed to send {message_type} message to user {user_id_notify}: {e}")
            
            result_text = f"✅ {message_type.replace('_', ' ').title()} message sent to {notification_count} users in {region}!"
            
            if muted_count > 0:
                result_text += f"\n🔕 ({muted_count} users skipped - notifications muted)"
            
            # Show results without modifying the original message to preserve customer name links
            await query.answer(result_text, show_alert=True)
        
        elif data == "ping_multiple_regions":
            # Show region selection for ping multiple regions in a new message to preserve original order message
            ping_buttons = []
            for region in REGIONS.keys():
                user_count = len([uid for uid, reg in user_regions.items() if reg == region])
                muted_count = len([uid for uid, reg in user_regions.items() if reg == region and is_user_muted(uid)])
                ping_buttons.append([InlineKeyboardButton(f"{region} ({user_count-muted_count} active, {muted_count} muted)", callback_data=f"ping_region_{region}")])
            
            ping_buttons.append([InlineKeyboardButton("📶 Ping ALL Regions", callback_data="ping_region_all")])
            
            # Send new message instead of editing the original order message to preserve customer name links
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=f"📶 **Ping Multiple Regions**\n\n"
                     f"Select regions to send a general update:",
                reply_markup=InlineKeyboardMarkup(ping_buttons),
                parse_mode="Markdown"
            )
        
        elif data.startswith("ping_region_"):
            # Handle ping region selection
            region_to_ping = data.replace("ping_region_", "")
            ping_message = "🚗 **Shop Heading Your Way!**\n\nWe're heading to deliver an order near your area - check /menu if you need anything!\n\n⚡ **Order now for faster ETA times and lower minimum order amounts.** If we're further out when you order, there's a chance we can't make it to you if your order doesn't hit the required minimum amount."
            
            notification_count = 0
            muted_count = 0
            
            if region_to_ping == "all":
                # Ping all regions
                for user_id_notify in user_regions.keys():
                    if is_user_muted(user_id_notify):
                        muted_count += 1
                        continue
                    
                    try:
                        await context.bot.send_message(
                            chat_id=user_id_notify,
                            text=ping_message,
                            parse_mode="Markdown"
                        )
                        notification_count += 1
                    except Exception as e:
                        print(f"⚠️ Failed to ping user {user_id_notify}: {e}")
                
                result_text = f"✅ Ping sent to {notification_count} users in ALL regions!"
            else:
                # Ping specific region
                for user_id_notify, reg in user_regions.items():
                    if reg == region_to_ping:
                        if is_user_muted(user_id_notify):
                            muted_count += 1
                            continue
                        
                        try:
                            await context.bot.send_message(
                                chat_id=user_id_notify,
                                text=ping_message,
                                parse_mode="Markdown"
                            )
                            notification_count += 1
                        except Exception as e:
                            print(f"⚠️ Failed to ping user {user_id_notify}: {e}")
                
                result_text = f"✅ Ping sent to {notification_count} users in {region_to_ping}!"
            
            if muted_count > 0:
                result_text += f"\n🔕 ({muted_count} users skipped - notifications muted)"
            
            # Keep the original admin buttons available
            await query.edit_message_text(
                query.message.text + f"\n\n{result_text}",
                reply_markup=query.message.reply_markup,
                parse_mode="Markdown"
            )

        elif data.startswith("ping_multiple_"):
            # Extract order ID from ping_multiple_{order_id} format
            order_id = data.replace("ping_multiple_", "")
            
            # Show region selection for ping multiple regions in a new message to preserve original order message
            ping_buttons = []
            for region in REGIONS.keys():
                user_count = len([uid for uid, reg in user_regions.items() if reg == region])
                muted_count = len([uid for uid, reg in user_regions.items() if reg == region and is_user_muted(uid)])
                ping_buttons.append([InlineKeyboardButton(f"{region} ({user_count-muted_count} active, {muted_count} muted)", callback_data=f"ping_region_{region}")])
            
            ping_buttons.append([InlineKeyboardButton("📶 Ping ALL Regions", callback_data="ping_region_all")])
            
            # Send new message instead of editing the original order message to preserve customer name links
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=f"📶 **Ping Multiple Regions** (Order #{order_id})\n\n"
                     f"Select regions to notify about delivery in their area:",
                reply_markup=InlineKeyboardMarkup(ping_buttons),
                parse_mode="Markdown"
            )
            
        elif data.startswith("confirm_order_"):
            # Extract order ID
            order_id = data.replace("confirm_order_", "")
            
            # Mark order as confirmed if it exists
            order_found = False
            for uid, orders_list in user_orders.items():
                for order in orders_list:
                    if order.get('order_id') == order_id:
                        order['status'] = 'confirmed'
                        order_found = True
                        
                        # Track purchase completion for reup logic
                        user_purchase_count[uid] = user_purchase_count.get(uid, 0) + 1
                        user_last_reup[uid] = datetime.now()
                        print(f"📦 User {uid} purchase count updated to {user_purchase_count[uid]}, last order time recorded")
                        
                        # Record order completion for activity tracking
                        record_completed_order(uid)
                        
                        # Check if this user was referred and trigger reward for inviter (on first purchase only)
                        if user_purchase_count[uid] == 1:  # First purchase
                            # Find who referred this user
                            for referrer_id, referred_users in referral_tracking.items():
                                if uid in referred_users:
                                    print(f"🎯 Triggering referral reward: {referrer_id} referred {uid} who just made their first purchase")
                                    # Trigger reward notification for the referrer
                                    try:
                                        import asyncio
                                        asyncio.create_task(notify_inviter_of_reward(referrer_id, uid, context))
                                    except Exception as e:
                                        print(f"❌ Failed to trigger referral reward: {e}")
                                    break
                        
                        # Apply auto-mute based on user's notification settings
                        user_settings = user_reup_settings.get(uid, {'mute_days': 1})
                        mute_days = user_settings.get('mute_days', 1)
                        
                        if mute_days > 0:
                            # Regular mute (1-12 days)
                            mute_until = datetime.now() + timedelta(days=mute_days)
                            user_notification_mutes[uid] = mute_until
                            print(f"🔕 User {uid} auto-muted until {mute_until} ({mute_days} days) after purchase")
                        
                        # Fetch driver/admin name who confirmed the order for clickable mention
                        driver_name = "Driver"
                        driver_id = user_id  # The admin who clicked the confirm button
                        try:
                            driver_chat = await context.bot.get_chat(driver_id)
                            driver_name = driver_chat.first_name or "Driver"
                            print(f"👤 Driver name fetched: {driver_name} (ID: {driver_id})")
                        except Exception as e:
                            print(f"⚠️ Failed to fetch driver name: {e}")
                        
                        # Build payment methods section
                        payment_section = ""
                        if payment_methods.get('apple_pay_number') or payment_methods.get('zelle_number') or payment_methods.get('cashapp_cashtag'):
                            payment_section = "\n\n💳 **Payment Methods:**\n"
                            if payment_methods.get('apple_pay_number'):
                                payment_section += f"🍎 **Apple Pay:** `{payment_methods['apple_pay_number']}`\n"
                            if payment_methods.get('zelle_number'):
                                payment_section += f"💸 **Zelle:** `{payment_methods['zelle_number']}`\n"
                            if payment_methods.get('cashapp_cashtag'):
                                payment_section += f"💚 **Cash App:** `{payment_methods['cashapp_cashtag']}`\n"
                            if payment_methods.get('cashapp_link'):
                                payment_section += f"🔗 [Open Cash App]({payment_methods['cashapp_link']})\n"
                            if payment_methods.get('payment_description'):
                                payment_section += f"\n💬 {payment_methods['payment_description']}\n"
                        
                        # Notify customer with driver information
                        try:
                            await context.bot.send_message(
                                chat_id=uid,
                                text=f"✅ **Order Confirmed!**\n\nYour order `{order_id}` has been confirmed and you're now in our delivery route!\n\n👤 **Your driver:** [{driver_name}](tg://user?id={driver_id})\n\n🚗 **A driver will provide an ETA as soon as they're able to.**{payment_section}\n\n📱 We'll keep you updated with delivery progress. Thanks for choosing TTK!",
                                parse_mode="Markdown"
                            )
                            print(f"✅ Order {order_id} confirmed and customer {uid} notified with driver {driver_name}")
                        except Exception as e:
                            print(f"⚠️ Failed to notify customer {uid} of order confirmation: {e}")
                        break
                if order_found:
                    break
            
            # Add checkmark to the confirm order button text to show action was taken
            current_markup = query.message.reply_markup
            if current_markup and current_markup.inline_keyboard:
                new_keyboard = []
                for row in current_markup.inline_keyboard:
                    new_row = []
                    for button in row:
                        if button.callback_data == data:  # This is the clicked button
                            # Add checkmark if not already present
                            if not button.text.startswith("✅"):
                                new_text = f"✅ {button.text}"
                                new_button = InlineKeyboardButton(new_text, callback_data=button.callback_data)
                                new_row.append(new_button)
                            else:
                                new_row.append(button)  # Already has checkmark
                        else:
                            new_row.append(button)  # Keep other buttons unchanged
                    new_keyboard.append(new_row)
                
                await query.edit_message_reply_markup(
                    reply_markup=InlineKeyboardMarkup(new_keyboard)
                )


    async def schedule_sale_end(context):
        """Schedule fire sale to end at 2 AM EST"""
        global sale_end_job
        import pytz
        
        # Get current time in EST
        est = pytz.timezone('US/Eastern')
        now = datetime.now(est)
        
        # Calculate next 2 AM EST
        next_2am = now.replace(hour=2, minute=0, second=0, microsecond=0)
        if now.hour >= 2:
            # If it's already past 2 AM, schedule for tomorrow
            next_2am += timedelta(days=1)
        
        # Schedule the job
        sale_end_job = context.job_queue.run_once(
            auto_end_fire_sale,
            next_2am,
            name="fire_sale_auto_end"
        )
        
        print(f"🕐 Fire sale scheduled to end at: {next_2am.strftime('%Y-%m-%d %I:%M %p %Z')}")

    async def auto_end_fire_sale(context):
        """Automatically end fire sale at 2 AM EST"""
        if is_sale_active:
            success = restore_original_prices()
            if success:
                # Send end notification to all users
                end_message = (
                    "💰 **FIRE SALE ENDED!** 💰\n\n"
                    "⏰ **2 AM EST - Sale period concluded**\n\n"
                    "Prices have been restored to normal.\n\n"
                    "🛒 Check /menu for updated pricing.\n\n"
                    "Thanks for shopping our fire sale!"
                )
                
                notification_count = 0
                for user_id in user_regions.keys():
                    try:
                        await context.bot.send_message(
                            chat_id=user_id,
                            text=end_message,
                            parse_mode="Markdown"
                        )
                        notification_count += 1
                    except Exception as e:
                        print(f"⚠️ Failed to send auto-end notification to user {user_id}: {e}")
                
                print(f"🕐 AUTO-ENDED fire sale at 2 AM EST - notified {notification_count} users")


    # =================== Regional Admin Commands ===================
    async def set_region_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Admin command to change current serving region"""
        user_id = update.effective_user.id
    
        
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text("❌ This command is for admins only.")
            return
            
        if not context.args:
            region_list = "\n".join([f"• {region}" for region in REGIONS.keys()])
            await update.message.reply_text(
                f"🗺️ **Set Current Serving Region**\n\n"
                f"📍 **Current:** {bot.location.current_serving_region}\n\n"
                f"**Available Regions:**\n{region_list}\n\n"
                f"Usage: `/setregion <region name>`",
                parse_mode="Markdown"
            )
            return
            
        new_region = " ".join(context.args)
        if new_region not in REGIONS:
            await update.message.reply_text(f"❌ Region '{new_region}' not found. Use `/setregion` to see available regions.")
            return
            
        old_region = bot.location.current_serving_region
        bot.location.current_serving_region = new_region
        
        await update.message.reply_text(
            f"✅ **Region Changed Successfully!**\n\n"
            f"📍 **From:** {old_region}\n"
            f"📍 **To:** {new_region}\n\n"
            f"🔔 The regional banner will now show: **CURRENTLY SERVING: {new_region.upper()}**\n\n"
            f"All customers using `/menu` will see the updated serving area.",
            parse_mode="Markdown"
        )
        print(f"🗺️ Admin {user_id} changed serving region from '{old_region}' to '{new_region}'")

    async def check_region_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Admin command to check current serving region"""
        user_id = update.effective_user.id
    
        
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text("❌ This command is for admins only.")
            return
            
        examples = ", ".join(REGIONS[bot.location.current_serving_region])
        await update.message.reply_text(
            f"🗺️ **Current Regional Status**\n\n"
            f"📍 **Currently Serving:** {bot.location.current_serving_region}\n"
            f"🏘️ **Example Areas:** {examples}\n\n"
            f"🔔 **Customer Banner:** CURRENTLY SERVING: {bot.location.current_serving_region.upper()}\n\n"
            f"💡 Use `/setregion <region>` to change serving area",
            parse_mode="Markdown"
        )
    
    # =================== Shop Gate Admin Commands ===================
    async def unlock_shop_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Admin command to unlock shop gate - allows users to join without referral codes"""
        global shop_unlocked
        user_id = update.effective_user.id
        
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text("❌ This command is for admins only.")
            return
        
        if shop_unlocked:
            await update.message.reply_text(
                "🔓 **Shop Gate Already Unlocked!**\n\n"
                "Users can currently join without referral codes.\n\n"
                "Use `/lock_shop` to require referral codes again.",
                parse_mode="Markdown"
            )
            return
        
        # Unlock the shop
        shop_unlocked = True
        save_bot_data()  # Save the change to database
        
        await update.message.reply_text(
            "🔓 **Shop Gate Unlocked Successfully!**\n\n"
            "✅ Users can now join without referral codes\n"
            "✅ New members will be marked as 'Open Gate' joiners\n"
            "✅ All verification requirements bypassed\n\n"
            "🔒 Use `/lock_shop` to require referral codes again",
            parse_mode="Markdown"
        )
        print(f"🔓 Admin {user_id} unlocked shop gate - users can join without referrals")

    async def lock_shop_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Admin command to lock shop gate - requires referral codes for new users"""
        global shop_unlocked
        user_id = update.effective_user.id
        
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text("❌ This command is for admins only.")
            return
        
        if not shop_unlocked:
            await update.message.reply_text(
                "🔒 **Shop Gate Already Locked!**\n\n"
                "Users currently need referral codes to join.\n\n"
                "Use `/unlock_shop` to allow open access.",
                parse_mode="Markdown"
            )
            return
        
        # Lock the shop
        shop_unlocked = False
        save_bot_data()  # Save the change to database
        
        await update.message.reply_text(
            "🔒 **Shop Gate Locked Successfully!**\n\n"
            "✅ Users now need referral codes to join\n"
            "✅ Normal verification process restored\n"
            "✅ Existing members remain unaffected\n\n"
            "🔓 Use `/unlock_shop` to allow open access again",
            parse_mode="Markdown"
        )
        print(f"🔒 Admin {user_id} locked shop gate - referral codes now required")
    
    
    async def delete_products_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Admin command to delete products from the catalog"""
        user_id = update.effective_user.id
        
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text("❌ This command is for admins only.")
            return
        
        # Get current products by category
        products_data = get_products_for_user(user_id)
        
        if not products_data:
            await update.message.reply_text(
                "📦 **No Products Available**\n\n"
                "No products are currently available to delete.\n\n"
                "Use `/create` to add products first!",
                parse_mode="Markdown"
            )
            return
        
        # Filter out special categories that shouldn't be deleted through this interface
        deletable_categories = {k: v for k, v in products_data.items() 
                              if k not in ['🎉 Combo Deals', '🔒 Exclusive Menu'] and v}
        
        if not deletable_categories:
            await update.message.reply_text(
                "📦 **No Deletable Products**\n\n"
                "No regular products are available to delete.\n\n"
                "Only combo deals and exclusive menu items are present, which are managed separately.",
                parse_mode="Markdown"
            )
            return
        
        # Create category selection buttons
        category_buttons = []
        for category, products in deletable_categories.items():
            category_buttons.append([
                InlineKeyboardButton(
                    f"{category} ({len(products)} products)",
                    callback_data=f"delete_category_{category}"
                )
            ])
        
        category_buttons.append([InlineKeyboardButton("❌ Cancel", callback_data="delete_cancel")])
        
        # Initialize deletion session
        product_deletion_sessions[user_id] = {
            'step': 'category_selection',
            'selected_products': {},
            'categories': list(deletable_categories.keys()),
            'created_at': datetime.now()
        }
        
        await update.message.reply_text(
            f"🗑️ **DELETE PRODUCTS**\n\n"
            f"Select a category to manage:\n\n"
            f"⚠️ **Warning:** Deleted products cannot be recovered!\n"
            f"⚠️ **Limit:** Do not delete more than 2 items at a time\n"
            f"📊 **Total deletable products:** {sum(len(products) for products in deletable_categories.values())}",
            reply_markup=InlineKeyboardMarkup(category_buttons),
            parse_mode="Markdown"
        )
    
    async def handle_admin_custom_notification_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Dedicated handler for admin custom notification text input"""
        user_id = update.effective_user.id
        print(f"🟡 DEBUG: Admin handler called by user {user_id}, text: '{update.message.text}'")
        
        # Only handle for admins with pending custom notification input
        # If user is admin but not in notification state, let other handlers process the message
        if user_id not in ADMIN_USER_IDS:
            print(f"🔵 DEBUG: User {user_id} not in admin list, passing to other handlers")
            return
        
        # Check if admin is in custom alert state (new order-specific custom alerts)
        if user_id in custom_alert_state:
            print(f"🔵 DEBUG: Admin {user_id} in custom alert state, handling custom alert message")
            
            custom_message = update.message.text.strip()
            alert_info = custom_alert_state[user_id]
            region = alert_info['region']
            order_id = alert_info['order_id']
            
            # Send custom message to all users in the region
            notification_count = 0
            muted_count = 0
            
            for user_id_notify, reg in user_regions.items():
                if reg == region:
                    # Check if user is muted
                    if is_user_muted(user_id_notify):
                        muted_count += 1
                        print(f"🔕 Skipping custom alert to user {user_id_notify} - currently muted")
                        continue
                    
                    try:
                        await context.bot.send_message(
                            chat_id=user_id_notify,
                            text=f"💬 **Custom Update for {region}!**\n\n{custom_message}",
                            parse_mode="Markdown"
                        )
                        notification_count += 1
                    except Exception as e:
                        print(f"⚠️ Failed to send custom alert to user {user_id_notify}: {e}")
            
            # Send confirmation to admin
            result_text = f"✅ **Custom alert sent to {notification_count} users in {region}!**"
            if muted_count > 0:
                result_text += f"\n🔕 ({muted_count} users skipped - notifications muted)"
            
            await update.message.reply_text(result_text, parse_mode="Markdown")
            
            # Clean up the state
            del custom_alert_state[user_id]
            return
        
        # If admin but not in notification state, don't handle this message (let other handlers process it)  
        if user_id not in admin_custom_notification_state:
            print(f"🔵 DEBUG: Admin {user_id} not in notification state, passing to other handlers")
            return
        
        print(f"🟢 DEBUG: Admin {user_id} in notification state, processing message")
        
        if admin_custom_notification_state[user_id].get('step') == 'waiting_custom_message':
            custom_message = update.message.text.strip()
            
            # Store the custom message
            admin_custom_notification_state[user_id]['custom_message'] = custom_message
            admin_custom_notification_state[user_id]['step'] = 'message_ready'
            admin_custom_notification_state[user_id]['notification_type'] = 'custom'
            
            # Show region selection for custom message
            region_buttons = [
                [InlineKeyboardButton("🌐 ALL Regions", callback_data="send_notif_custom_all")],
                [InlineKeyboardButton("📍 Current Serving Region", callback_data="send_notif_custom_current")],
                [InlineKeyboardButton("🎯 Select Multiple Regions", callback_data="multi_select_custom")],
                [InlineKeyboardButton("─" * 30, callback_data="separator")]
            ]
            
            # Add individual regions
            for region in REGIONS.keys():
                user_count = len([uid for uid, reg in user_regions.items() if reg == region])
                muted_count = len([uid for uid, reg in user_regions.items() if reg == region and is_user_muted(uid)])
                active_count = user_count - muted_count
                region_buttons.append([InlineKeyboardButton(f"📍 {region} ({active_count} active)", callback_data=f"send_notif_custom_{region}")])
            
            region_buttons.append([InlineKeyboardButton("🔙 Back to Types", callback_data="admin_send_notification")])
            
            await update.message.reply_text(
                f"✅ **Custom Message Saved!**\n\n"
                f"📝 **Message:** {custom_message[:100]}{'...' if len(custom_message) > 100 else ''}\n\n"
                f"🎯 **Choose region target:**\n\n"
                f"🌐 Send to all regions at once\n"
                f"📍 Current serving region only ({bot.location.current_serving_region})\n"
                f"🎯 Select multiple regions manually\n"
                f"📍 Individual region selection\n\n"
                f"🔕 Muted users will be automatically skipped",
                reply_markup=InlineKeyboardMarkup(region_buttons),
                parse_mode="Markdown"
            )
            return
        
        elif admin_custom_notification_state[user_id].get('step') == 'waiting_hard_message':
            hard_message = update.message.text.strip()
            
            # Get verified user count for confirmation
            verified_count = await get_verified_user_count()
            
            # Store the hard message
            admin_custom_notification_state[user_id]['hard_message'] = hard_message
            admin_custom_notification_state[user_id]['step'] = 'confirm_hard'
            
            await update.message.reply_text(
                f"⚠️ **CONFIRM HARD NOTIFICATION**\n\n"
                f"📝 **Message Preview:**\n{hard_message[:200]}{'...' if len(hard_message) > 200 else ''}\n\n"
                f"👥 **Will send to:** {verified_count} verified users\n\n"
                f"🔓 **This bypasses ALL filters:**\n"
                f"• Muted users ✅\n"
                f"• Cooldown users ✅\n"
                f"• Non-reup users ✅\n\n"
                f"⚡ **Are you absolutely sure?**",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ YES, Send to Everyone", callback_data="confirm_hard_send")],
                    [InlineKeyboardButton("❌ Cancel", callback_data="admin_send_notification")]
                ]),
                parse_mode="Markdown"
            )
            return
    
    async def handle_template_creation_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle messages during template creation workflow"""
        user_id = update.effective_user.id
        
        if user_id not in combo_template_sessions:
            return  # Not in template creation mode
            
        session = combo_template_sessions[user_id]
        step = session['step']
        template_data = session['template_data']
        
        if step == 'name':
            template_data['name'] = update.message.text.strip()
            session['step'] = 'description'
            
            await update.message.reply_text(
                f"🎯 **Create Combo Template - Step 2/4**\n\n"
                f"✅ **Name:** {template_data['name']}\n\n"
                f"**Template Description:**\n"
                f"Enter a brief description of this template\n"
                f"(e.g., \"Choose any flower and cart combo\")\n\n"
                f"Type your description:",
                parse_mode="Markdown"
            )
            
        elif step == 'description':
            template_data['description'] = update.message.text.strip()
            session['step'] = 'categories'
            
            # Show category selection interface with dynamic detection
            available_categories, _ = get_available_categories_for_combos(user_id, is_admin=True)
            category_buttons = []
            
            # Add buttons for all available categories
            for category in available_categories:
                selected = "✅ " if category in template_data['categories'] else ""
                category_buttons.append([InlineKeyboardButton(
                    f"{selected}{category}", 
                    callback_data=f"template_cat_{category}"
                )])
            
            # Add done button
            done_text = "✅ Done (Categories Selected)" if len(template_data['categories']) >= 2 else "❌ Done (Need 2+ categories)"
            category_buttons.append([InlineKeyboardButton(done_text, callback_data="template_cat_done")])
            
            await update.message.reply_text(
                f"🎯 **Create Combo Template - Step 3/4**\n\n"
                f"✅ **Name:** {template_data['name']}\n"
                f"✅ **Description:** {template_data['description']}\n\n"
                f"**Product Categories:**\n"
                f"Select 2-3 categories for this combo template\n\n"
                f"**Selected:** {', '.join(template_data['categories']) if template_data['categories'] else 'None'}\n\n"
                f"Click categories to add/remove:",
                reply_markup=InlineKeyboardMarkup(category_buttons),
                parse_mode="Markdown"
            )
            
        elif step == 'discount':
            try:
                discount = int(update.message.text.strip())
                if discount < 1 or discount > 99:
                    await update.message.reply_text(
                        f"❌ **Invalid Discount**\n\n"
                        f"Please enter a number between 1 and 99 for the discount amount."
                    )
                    return
                    
                template_data['discount_amount'] = discount
                
                # Generate template ID and finalize
                template_id = f"template_{len(combo_templates) + 1:03d}"
                template_data['id'] = template_id
                
                # Create the template
                new_template = template_data.copy()
                combo_templates.append(new_template)
                save_bot_data()  # Save after creating template
                
                # Show success message
                categories_text = " + ".join(new_template['categories'])
                await update.message.reply_text(
                    f"✅ **Template Created Successfully!**\n\n"
                    f"📝 **Name:** {new_template['name']}\n"
                    f"📄 **Description:** {new_template['description']}\n"
                    f"🏷️ **Categories:** {categories_text}\n"
                    f"💰 **Discount:** ${new_template['discount_amount']}\n"
                    f"📊 **Products:** {new_template['min_products']}-{new_template['max_products']}\n"
                    f"✅ **Status:** Enabled\n\n"
                    f"🎉 **Template is now active!** Customers can create combos using this template.",
                    parse_mode="Markdown"
                )
                
                # Clean up session
                del combo_template_sessions[user_id]
                
                print(f"🎯 Admin {user_id} created template '{new_template['name']}' with ${new_template['discount_amount']} discount")
                
            except ValueError:
                await update.message.reply_text(
                    f"❌ **Invalid Input**\n\n"
                    f"Please enter a number between 1 and 99 for the discount amount.\n\n"
                    f"Examples: 15, 20, 25"
                )
                
        elif step == 'edit_discount':
            # Handle discount editing
            try:
                discount = int(update.message.text.strip())
                if discount < 1 or discount > 99:
                    await update.message.reply_text(
                        f"❌ **Invalid Discount**\n\n"
                        f"Please enter a number between 1 and 99 for the discount amount."
                    )
                    return
                
                template_id = session['template_id']
                old_discount = combo_templates[template_id]['discount_amount']
                
                # Update the template
                combo_templates[template_id]['discount_amount'] = discount
                save_bot_data()  # Save changes
                
                await update.message.reply_text(
                    f"✅ **Discount Updated!**\n\n"
                    f"📝 **Template:** {combo_templates[template_id]['name']}\n"
                    f"📊 **Old Discount:** ${old_discount}\n"
                    f"💰 **New Discount:** ${discount}\n\n"
                    f"🎉 **Changes saved successfully!**",
                    parse_mode="Markdown"
                )
                
                # Clean up session
                del combo_template_sessions[user_id]
                
                print(f"🎯 Admin {user_id} updated template discount from ${old_discount} to ${discount}")
                
            except ValueError:
                await update.message.reply_text(
                    f"❌ **Invalid Input**\n\n"
                    f"Please enter a number between 1 and 99 for the discount amount.\n\n"
                    f"Examples: 15, 20, 25"
                )

    
    async def handle_admin_menu_image_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle admin input for menu image URL"""
        user_id = update.message.from_user.id
        text = update.message.text.strip()
        
        # Clear the awaiting state
        context.user_data['awaiting_menu_image'] = False
        
        # Validate URL
        if not (text.startswith('http://') or text.startswith('https://')):
            await update.message.reply_text(
                "❌ **Invalid URL**\n\n"
                "Please provide a valid URL starting with http:// or https://\n\n"
                "Example: https://example.com/image.jpg",
                parse_mode="Markdown"
            )
            return
            
        # Test the image by trying to send it
        try:
            # Try to send a preview first
            await update.message.reply_photo(
                photo=text,
                caption="🖼️ **Image Preview**\n\nThis is how your menu image will look. Setting it now...",
                parse_mode="Markdown"
            )
            
            # If successful, save the URL
            menu_image_url = text
            save_bot_data()
            
            await update.message.reply_text(
                "✅ **Menu Image Set Successfully!**\n\n"
                f"🖼️ **Image URL:** {text}\n\n"
                "Customers will now see this image when they use `/menu`.\n\n"
                "💡 Use `/admin` → Menu Aesthetics to preview or change it anytime.",
                parse_mode="Markdown"
            )
            
        except Exception as e:
            await update.message.reply_text(
                f"❌ **Error Loading Image**\n\n"
                f"Could not load the image from the provided URL:\n`{text}`\n\n"
                f"**Error:** {str(e)}\n\n"
                "Please check:\n"
                "• URL is correct and publicly accessible\n"
                "• Image format is supported (jpg, png, gif)\n"
                "• No authentication required to access the image",
                parse_mode="Markdown"
            )
    
    async def handle_admin_announcement_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle admin input for daily announcement"""
        global daily_announcements
        user_id = update.message.from_user.id
        text = update.message.text.strip()
        
        # Clear the awaiting state
        context.user_data['awaiting_announcement'] = False
        
        # Validate announcement length
        if len(text) > 300:
            await update.message.reply_text(
                "❌ **Announcement Too Long**\n\n"
                f"Current length: {len(text)} characters\n"
                f"Maximum allowed: 300 characters\n\n"
                "Please shorten your message and try again.",
                parse_mode="Markdown"
            )
            return
            
        # Save the announcement
        daily_announcements = {
            'enabled': True,
            'message': text
        }
        save_bot_data()
        
        await update.message.reply_text(
            "✅ **Daily Announcement Set!**\n\n"
            f"📢 **DAILY ANNOUNCEMENT**\n{text}\n\n"
            "This message will now appear at the top of the main menu for all customers.\n\n"
            "💡 Use `/admin` → Message Board to view, edit, or remove it anytime.",
            parse_mode="Markdown"
        )

    async def handle_admin_gate_message_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle admin input for security gate message"""
        global gate_message
        user_id = update.message.from_user.id
        text = update.message.text.strip()
        
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text(
                "❌ **Access Denied**\n\nThis function is restricted to administrators only.",
                parse_mode="Markdown"
            )
            return
        
        # Clear the awaiting state
        context.user_data['awaiting_gate_message'] = False
        
        # Validate message length
        if len(text) > 200:
            await update.message.reply_text(
                "❌ **Gate Message Too Long**\n\n"
                f"Current length: {len(text)} characters\n"
                f"Maximum allowed: 200 characters\n\n"
                "Please shorten your message and try again.",
                parse_mode="Markdown"
            )
            return
            
        # Save the gate message
        gate_message = text
        save_bot_data()
        
        await update.message.reply_text(
            "✅ **Security Gate Message Set!**\n\n"
            f"💬 **Gate Message:** {text}\n\n"
            "This message will appear on the verification screen when the gate is unlocked.\n\n"
            "💡 Use `/admin` → Security Gate Settings to view, edit, or clear it anytime.",
            parse_mode="Markdown"
        )
    
    async def handle_admin_verification_screen_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle admin input for custom verification screen message"""
        global verification_screen_message
        user_id = update.message.from_user.id
        text = update.message.text.strip()
        
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text(
                "❌ **Access Denied**\n\nThis function is restricted to administrators only.",
                parse_mode="Markdown"
            )
            return
        
        # Clear the awaiting state
        context.user_data['awaiting_verification_screen_message'] = False
        
        # Validate message length (more generous for verification screen)
        if len(text) > 500:
            await update.message.reply_text(
                "❌ **Verification Message Too Long**\n\n"
                f"Current length: {len(text)} characters\n"
                f"Maximum allowed: 500 characters\n\n"
                "Please shorten your message and try again.",
                parse_mode="Markdown"
            )
            return
            
        # Save the verification screen message
        verification_screen_message = text
        save_bot_data()
        
        await update.message.reply_text(
            "✅ **Verification Screen Message Set!**\n\n"
            f"💬 **Message Preview:**\n{text[:200]}{'...' if len(text) > 200 else ''}\n\n"
            "This message will appear when users need a referral code (gate locked mode).\n\n"
            "💡 Use `/admin` → Security Gate Settings → View Gate to preview it.",
            parse_mode="Markdown"
        )
    
    async def handle_admin_kick_by_id_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle admin input for kicking user by Telegram ID"""
        user_id = update.message.from_user.id
        text = update.message.text.strip()
        
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text(
                "❌ **Access Denied**\n\nThis function is restricted to administrators only.",
                parse_mode="Markdown"
            )
            return
        
        # Clear the awaiting state
        context.user_data['awaiting_kick_user_id'] = False
        
        # Validate it's a number
        try:
            target_user_id = int(text)
        except ValueError:
            await update.message.reply_text(
                "❌ **Invalid User ID**\n\n"
                f"'{text}' is not a valid Telegram ID number.\n\n"
                "Please enter a numeric ID like: 1234567890",
                parse_mode="Markdown"
            )
            return
        
        # Check if user exists in our system
        if target_user_id not in verified_users and target_user_id not in user_verification_data:
            await update.message.reply_text(
                f"⚠️ **User Not Found**\n\n"
                f"User ID `{target_user_id}` is not in the system.\n\n"
                f"Note: You can only kick users who have joined the bot.",
                parse_mode="Markdown"
            )
            return
        
        # Kick the user (remove verification)
        if target_user_id in verified_users:
            verified_users.remove(target_user_id)
            # Mark kicked in verification data
            if target_user_id in user_verification_data:
                user_verification_data[target_user_id]['kicked_date'] = datetime.now().strftime('%Y-%m-%d')
        
        # Update database directly to ensure persistence
        try:
            with get_db_connection() as conn:
                if conn:
                    cursor = conn.cursor()
                    cursor.execute("""
                        UPDATE users 
                        SET is_verified = FALSE, updated_at = NOW() 
                        WHERE user_id = %s
                    """, (target_user_id,))
                    conn.commit()
                    print(f"✅ Database updated: User {target_user_id} set to is_verified=FALSE")
        except Exception as e:
            print(f"⚠️ Database update warning: {e}")
        
        # Save in-memory data
        save_bot_data()
        
        # Get user info for confirmation
        user_info = user_verification_data.get(target_user_id, {})
        user_name = user_info.get('first_name', f'User {target_user_id}')
        
        await update.message.reply_text(
            f"✅ **User Kicked Successfully**\n\n"
            f"👤 **User:** {user_name}\n"
            f"🆔 **ID:** `{target_user_id}`\n\n"
            f"👢 User has been kicked and unverified.\n"
            f"✅ They can re-verify with a valid referral code/link.\n\n"
            f"💡 Use `/admin` → View Members to check their status.",
            parse_mode="Markdown"
        )
        
        print(f"👢 ADMIN: User {user_id} kicked user {target_user_id} via ID input")
    
    async def handle_admin_ban_by_id_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle admin input for banning user by Telegram ID"""
        user_id = update.message.from_user.id
        text = update.message.text.strip()
        
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text(
                "❌ **Access Denied**\n\nThis function is restricted to administrators only.",
                parse_mode="Markdown"
            )
            return
        
        # Clear the awaiting state
        context.user_data['awaiting_ban_user_id'] = False
        
        # Validate it's a number
        try:
            target_user_id = int(text)
        except ValueError:
            await update.message.reply_text(
                "❌ **Invalid User ID**\n\n"
                f"'{text}' is not a valid Telegram ID number.\n\n"
                "Please enter a numeric ID like: 1234567890",
                parse_mode="Markdown"
            )
            return
        
        # Check if user exists in our system
        if target_user_id not in verified_users and target_user_id not in user_verification_data:
            await update.message.reply_text(
                f"⚠️ **User Not Found**\n\n"
                f"User ID `{target_user_id}` is not in the system.\n\n"
                f"Note: You can only ban users who have joined the bot.",
                parse_mode="Markdown"
            )
            return
        
        # Ban the user
        blocked_users.add(target_user_id)
        
        # If user was verified, unverify them
        if target_user_id in verified_users:
            verified_users.remove(target_user_id)
            # Mark banned in verification data
            if target_user_id in user_verification_data:
                user_verification_data[target_user_id]['banned_date'] = datetime.now().strftime('%Y-%m-%d')
        
        # Update database directly to ensure persistence
        try:
            with get_db_connection() as conn:
                if conn:
                    cursor = conn.cursor()
                    cursor.execute("""
                        UPDATE users 
                        SET is_blocked = TRUE, is_verified = FALSE, updated_at = NOW() 
                        WHERE user_id = %s
                    """, (target_user_id,))
                    conn.commit()
                    print(f"✅ Database updated: User {target_user_id} set to is_blocked=TRUE, is_verified=FALSE")
        except Exception as e:
            print(f"⚠️ Database update warning: {e}")
        
        # Save in-memory data
        save_bot_data()
        
        # Get user info for confirmation
        user_info = user_verification_data.get(target_user_id, {})
        user_name = user_info.get('first_name', f'User {target_user_id}')
        
        await update.message.reply_text(
            f"✅ **User Banned Successfully**\n\n"
            f"👤 **User:** {user_name}\n"
            f"🆔 **ID:** `{target_user_id}`\n\n"
            f"🚫 User has been permanently banned.\n"
            f"❌ They cannot re-verify even with valid codes.\n\n"
            f"This user has been blocked and unverified.\n\n"
            f"💡 Use `/admin` → View Banned Members to manage banned users.",
            parse_mode="Markdown"
        )
        
        print(f"🚫 ADMIN: User {user_id} blocked user {target_user_id} via ID input")

    async def handle_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle text messages for verification codes, combo creation and other workflows"""
        global ADMIN_USER_IDS
        user_id = update.message.from_user.id
        text = update.message.text
        print(f"🟠 DEBUG: Text handler called by user {user_id}, text: '{text}'")
        
        # Update user name data if they're verified
        if user_id in verified_users:
            update_user_name_from_interaction(user_id, update.message.from_user)
        
        # Check for admin gate message input (admin only)
        if context.user_data.get('awaiting_gate_message'):
            await handle_admin_gate_message_input(update, context)
            return
        
        # Check for admin verification screen message input (admin only)
        if context.user_data.get('awaiting_verification_screen_message'):
            await handle_admin_verification_screen_input(update, context)
            return
        
        # Check for admin kick by ID input (admin only)
        if context.user_data.get('awaiting_kick_user_id'):
            await handle_admin_kick_by_id_input(update, context)
            return
        
        # Check for admin ban by ID input (admin only)
        if context.user_data.get('awaiting_ban_user_id'):
            await handle_admin_ban_by_id_input(update, context)
            return
        
        # Check for competition enrollment name input
        if user_id in competition_enrollment_state:
            await handle_competition_name_input(update, context)
            return
        
        # Handle add admin input (owner only)
        if context.user_data.get('awaiting_admin_add'):
            if user_id != OWNER_USER_ID:
                await update.message.reply_text("⛔ Owner access only")
                return
            
            context.user_data['awaiting_admin_add'] = False
            
            # Validate user ID
            try:
                new_admin_id = int(text.strip())
            except ValueError:
                await update.message.reply_text(
                    "❌ Invalid user ID. Must be a number.\n\nTry again with /admin",
                    parse_mode="Markdown"
                )
                return
            
            # Check if already admin
            if new_admin_id in ADMIN_USER_IDS:
                await update.message.reply_text(
                    f"⚠️ User `{new_admin_id}` is already an admin!",
                    parse_mode="Markdown"
                )
                return
            
            # Add to database
            success = add_admin(new_admin_id, user_id)
            
            if success:
                # Update in-memory list (modify in-place to preserve references)
                ADMIN_USER_IDS.clear()
                ADMIN_USER_IDS.extend(get_all_admins())
                
                await update.message.reply_text(
                    f"✅ **Admin Added Successfully!**\n\n"
                    f"User `{new_admin_id}` now has admin access.\n\n"
                    f"Total admins: {len(ADMIN_USER_IDS)}",
                    parse_mode="Markdown"
                )
            else:
                await update.message.reply_text(
                    "❌ Failed to add admin. Please try again.",
                    parse_mode="Markdown"
                )
            return
        
        # Check for referral code input first (highest priority)
        if user_id in awaiting_referral_input:
            await handle_referral_code_input(update, context)
            return
        
        # Check for direct price input during product creation
        if user_id in product_creation_sessions:
            session = product_creation_sessions[user_id]
            if 'awaiting_price_input' in session:
                await handle_direct_price_input(update, context)
                return
        
        # NEW: Check for address input in checkout flow
        checkout_stage = context.user_data.get('checkout_stage')
        if checkout_stage == 'awaiting_address' and context.user_data.get('checkout_type') == 'delivery':
            await handle_address_input_for_delivery(update, context)
            return
        
        # Check for payment methods editing
        if user_id in payment_edit_state:
            field = payment_edit_state[user_id].get('field')
            if field in ['apple_pay_number', 'zelle_number', 'cashapp_cashtag', 'cashapp_link', 'payment_description']:
                # Process text input for payment methods
                value = text.strip()
                payment_methods[field] = value
                save_bot_data()
                
                # Clear edit state
                del payment_edit_state[user_id]
                
                # Send confirmation
                field_names = {
                    'apple_pay_number': 'Apple Pay Number',
                    'zelle_number': 'Zelle Number',
                    'cashapp_cashtag': 'Cash App Cashtag',
                    'cashapp_link': 'Cash App Link',
                    'payment_description': 'Payment Description'
                }
                field_name = field_names.get(field, field)
                
                await update.message.reply_text(
                    f"✅ **{field_name} Updated!**\n\n"
                    f"New value: {value[:100]}\n\n"
                    f"Use /admin to go back to the admin panel.",
                    parse_mode="Markdown"
                )
                print(f"💳 ADMIN: Updated {field} = {value[:50]}")
                return
        
        # Check for product editing
        if user_id in product_edit_state:
            field = product_edit_state[user_id].get('field')
            if field == 'name':
                await handle_product_name_input(update, context)
                return
            elif field == 'description':
                await handle_product_description_input(update, context)
                return
            elif field in ['price_tier_edit', 'price_tier_add']:
                await handle_product_price_tier_input(update, context)
                return
        
        # Continue with existing functionality - call the legacy handler
        await handle_combo_creation_text(update, context)
    
    async def handle_address_input_for_delivery(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle address input for the new simplified delivery checkout"""
        user_id = update.message.from_user.id
        address_text = update.message.text.strip()
        
        print(f"🚚 Address input received from user {user_id}: {address_text}")
        
        # Send immediate feedback to user while processing
        processing_msg = await update.message.reply_text(
            "⏳ **Processing your order...**\n\n"
            "Validating address and preparing your order.\n\n"
            "⚠️ **Please wait at least 10 seconds for order to confirm**",
            parse_mode="Markdown"
        )
        
        # Validate address input
        if not address_text or len(address_text) < 10:
            await update.message.reply_text(
                "❌ **Address Too Short**\n\n"
                "Please provide a complete delivery address.\n\n"
                "📍 *Include directional letters (N, S, E, W)*\n"
                "Example: 2354 N Broad St, Philadelphia, PA",
                parse_mode="Markdown"
            )
            return
        
        if len(address_text) > 200:
            await update.message.reply_text(
                "❌ **Address Too Long**\n\n"
                "Please provide a shorter address (200 characters max).",
                parse_mode="Markdown"
            )
            return
        
        # Use existing address validation and geocoding with emergency fallback
        try:
            coordinates = get_address_coordinates(address_text)
            
            # EMERGENCY FIX: Always accept address even if geocoding fails
            if not coordinates:
                print(f"⚠️ EMERGENCY: Geocoding failed for '{address_text}', using fallback Philadelphia center")
                # Use Philadelphia center as safe fallback
                lat, lon = 39.9526, -75.1652
            else:
                lat, lon = coordinates
                print(f"✅ Geocoded address: {address_text} -> {lat}, {lon}")
            
            user_region = detect_region_from_coordinates(lat, lon)
            
            # EMERGENCY FIX: Accept out-of-zone addresses with $100 minimum
            if not user_region:
                print(f"⚠️ EMERGENCY: Address outside service zones, accepting with $100 minimum")
                user_region = "Out of Zone"  # Allow order to proceed
            
            # Address is valid and in service area - create delivery order
            print(f"✅ Valid delivery address for user {user_id}: {address_text} -> {user_region}")
            
            # Format address with coordinates for distance calculation
            address_with_coords = f"{address_text}|{lat},{lon}"
            
            # Calculate driving time for dynamic minimum check
            try:
                driving_time_info = await calculate_driving_time(address_with_coords)
            except Exception as calc_error:
                print(f"⚠️ Error calculating driving time: {calc_error}")
                driving_time_info = None
            
            dynamic_minimum = minimum_order_amount  # Default ($30)
            
            if driving_time_info and 'duration_mins' in driving_time_info:
                dynamic_minimum = get_minimum_for_drive_time(driving_time_info['duration_mins'])
                print(f"📏 Dynamic minimum calculated: ${dynamic_minimum:.2f} for {driving_time_info['duration_mins']} min drive")
            elif driving_time_info is None:
                # Driver location not available or calculation failed - use highest tier for safety
                dynamic_minimum = distance_tiers.get('46+', 100)
                print(f"⚠️ Using highest minimum (${dynamic_minimum}) - distance calculation unavailable")
            else:
                # This catches cases where driving_time_info is not None but also doesn't have duration_mins
                # Should still use $100 fallback for safety
                dynamic_minimum = distance_tiers.get('46+', 100)
                print(f"⚠️ Using highest minimum (${dynamic_minimum}) - invalid distance data")
            
            # Calculate cart total with discounts
            cart_breakdown = calculate_cart_total_with_discounts(user_id)
            subtotal = cart_breakdown["subtotal"]
            
            # Check if order meets dynamic minimum
            if subtotal < dynamic_minimum:
                delta_needed = dynamic_minimum - subtotal
                drive_info = f" ({int(driving_time_info['duration_mins'])} min drive)" if driving_time_info and 'duration_mins' in driving_time_info else ""
                
                # Delete the processing message
                try:
                    await processing_msg.delete()
                except:
                    pass
                
                # Soft block: Show warning but allow them to proceed anyway
                if allow_conditional_orders:
                    # Store the conditional order info in context for order creation
                    context.user_data['is_conditional'] = True
                    context.user_data['amount_short'] = delta_needed
                    context.user_data['expected_minimum'] = dynamic_minimum
                    
                    # Store address with coordinates in order state for the force handler
                    order_address_state[user_id] = {
                        'address_name': 'Custom Delivery',
                        'address_text': address_with_coords,  # Include coordinates for distance calc
                        'delivery_mode': 'delivery',
                        'region': user_region
                    }
                    
                    await update.message.reply_text(
                        f"⚠️ **Order Below Minimum**\n\n"
                        f"**Your Total:** ${subtotal:.2f}\n"
                        f"**Minimum Order:** ${dynamic_minimum:.2f}{drive_info}\n"
                        f"**You're ${delta_needed:.2f} short**\n\n"
                        f"⚠️ Your order is below the minimum order amount, we might not be able to get to you unless another order in your area brings a driver closer to you. If you know shop is heading to your way soon ignore this message.\n\n"
                        f"You can still place this order, but fulfillment is not guaranteed.",
                        reply_markup=InlineKeyboardMarkup([
                            [InlineKeyboardButton("✅ Place Order Anyway", callback_data="delivery_force_direct")],
                            [InlineKeyboardButton("🛍️ Add More Items", callback_data="browse_products")],
                            [InlineKeyboardButton("🔙 Back to Cart", callback_data="view_cart")]
                        ]),
                        parse_mode="Markdown"
                    )
                    
                    # Clear checkout state since we're showing warning
                    context.user_data.pop('checkout_stage', None)
                    context.user_data.pop('checkout_type', None)
                    context.user_data.pop('checkout_started_at', None)
                    return
                else:
                    # Hard block: Don't allow order at all
                    # Delete the processing message
                    try:
                        await processing_msg.delete()
                    except:
                        pass
                    
                    await update.message.reply_text(
                        f"❌ **Order Below Minimum**\n\n"
                        f"**Your Total:** ${subtotal:.2f}\n"
                        f"**Minimum Order:** ${dynamic_minimum:.2f}{drive_info}\n"
                        f"**Add ${delta_needed:.2f} more** to reach the minimum.\n\n"
                        f"💡 The minimum changes based on driving distance to ensure fair pricing!",
                        reply_markup=InlineKeyboardMarkup([
                            [InlineKeyboardButton("🛍️ Continue", callback_data="browse_products")],
                            [InlineKeyboardButton("🔙 Back to Cart", callback_data="view_cart")]
                        ]),
                        parse_mode="Markdown"
                    )
                    
                    # Clear checkout state
                    context.user_data.pop('checkout_stage', None)
                    context.user_data.pop('checkout_type', None)
                    context.user_data.pop('checkout_started_at', None)
                    return
            
            # Order meets minimum - proceed
            print(f"✅ DEBUG - Order PASSED minimum check - proceeding with order placement")
            context.user_data['is_conditional'] = False
            
            # Set order state for delivery with coordinates
            order_address_state[user_id] = {
                'address_name': 'Custom Delivery',
                'address_text': address_with_coords,  # Include coordinates
                'delivery_mode': 'delivery',
                'region': user_region
            }
            
            # Delete processing message
            try:
                await processing_msg.delete()
            except:
                pass
            
            # Clear checkout state
            context.user_data.pop('checkout_stage', None)
            context.user_data.pop('checkout_type', None)
            context.user_data.pop('checkout_started_at', None)
            
            # Check if user can save more addresses (max 2) - load on-demand
            user_address_list = get_user_addresses(user_id, user_addresses)
            can_save = len(user_address_list) < 2
            
            # Display clean address (without coordinates)
            display_address = strip_coordinates_from_address(address_with_coords)
            
            if can_save:
                # Show save prompt only if they have < 2 addresses
                buttons = [
                    [InlineKeyboardButton("✅ Yes, Save for Future Orders", callback_data="checkout_save_address_yes")],
                    [InlineKeyboardButton("⏭️ No, Just This Once", callback_data="checkout_save_address_no")]
                ]
                
                await update.message.reply_text(
                    f"📍 **Address Confirmed!**\n\n"
                    f"**Delivery to:** {display_address}\n\n"
                    f"💾 **Would you like to save this address for future orders?**\n\n"
                    f"✨ Saving makes checkout faster next time!\n"
                    f"📌 You can save up to 2 addresses",
                    reply_markup=InlineKeyboardMarkup(buttons),
                    parse_mode="Markdown"
                )
                print(f"💾 Offered to save address during checkout (user has {len(user_address_list)}/2 saved)")
            else:
                # User already has 2 addresses, just place the order
                print(f"⏭️ Skipped save prompt (user already has 2/2 addresses) - placing order directly")
                await place_order_with_address_direct(update, context, user_id)
            
        except Exception as e:
            import traceback
            error_details = traceback.format_exc()
            print(f"❌ CRITICAL ERROR processing address for user {user_id}:")
            print(f"❌ Address: {address_text}")
            print(f"❌ Exception: {e}")
            print(f"❌ Full traceback:\n{error_details}")
            
            # EMERGENCY: Still try to process with fallback
            try:
                # Delete processing message
                try:
                    await processing_msg.delete()
                except:
                    pass
                
                # Accept order with $100 minimum as emergency fallback
                print(f"⚠️ EMERGENCY FALLBACK: Accepting order with $100 minimum")
                address_with_coords = f"{address_text}|39.9526,-75.1652"  # Philadelphia center
                
                order_address_state[user_id] = {
                    'address_name': 'Custom Delivery',
                    'address_text': address_with_coords,
                    'delivery_mode': 'delivery',
                    'region': 'Emergency Fallback'
                }
                
                context.user_data.pop('checkout_stage', None)
                context.user_data.pop('checkout_type', None)
                context.user_data.pop('checkout_started_at', None)
                
                await place_order_with_address_direct(update, context, user_id)
                return
            except Exception as fallback_error:
                print(f"❌ Even emergency fallback failed: {fallback_error}")
                await update.message.reply_text(
                    "❌ **Error Processing Address**\n\n"
                    "There was an error validating your address.\n"
                    "Please try again or contact support.",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🔙 Back to Cart", callback_data="back_to_cart")]
                    ]),
                    parse_mode="Markdown"
                )
    
    async def handle_product_name_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle text input for product name editing"""
        user_id = update.message.from_user.id
        
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text(
                "❌ **Access Denied**\n\nThis function is restricted to administrators only.",
                parse_mode="Markdown"
            )
            # Clear edit state to prevent confusion
            if user_id in product_edit_state:
                del product_edit_state[user_id]
            return
        
        new_name = update.message.text.strip()
        
        if not new_name:
            await update.message.reply_text(
                "❌ **Invalid Name**\n\nProduct name cannot be empty. Please try again:",
                parse_mode="Markdown"
            )
            return
        
        if len(new_name) > 50:
            await update.message.reply_text(
                f"❌ **Name Too Long**\n\nProduct name must be 50 characters or less.\n\n"
                f"Current length: {len(new_name)} characters\n\nPlease try again:",
                parse_mode="Markdown"
            )
            return
        
        # Get edit session data
        edit_session = product_edit_state[user_id]
        category = edit_session['category']
        product_index = edit_session['product_index']
        
        # Load current product data from database first
        products_data = load_products_from_database()
        old_name = products_data[category][product_index]['name']
        
        # Update product name using database helper (prevents deleted products from reappearing)
        update_product_in_database(category, product_index, {'name': new_name})
        
        # Clear edit state
        del product_edit_state[user_id]
        
        # Send confirmation
        await update.message.reply_text(
            f"✅ **Product Name Updated!**\n\n"
            f"**Old Name:** {old_name}\n"
            f"**New Name:** {new_name}\n\n"
            f"Changes have been saved to the system.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📦 Back to Product Manager", callback_data="admin_product_manager")],
                [InlineKeyboardButton("✏️ Edit This Product", callback_data=f"edit_product_{category}_{product_index}")],
                [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
            ])
        )
        
        print(f"✅ Product name updated: '{old_name}' -> '{new_name}' in {category} category")
    
    async def handle_product_description_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle text input for product description editing"""
        user_id = update.message.from_user.id
        
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text(
                "❌ **Access Denied**\n\nThis function is restricted to administrators only.",
                parse_mode="Markdown"
            )
            # Clear edit state to prevent confusion
            if user_id in product_edit_state:
                del product_edit_state[user_id]
            return
        
        new_description = update.message.text.strip()
        
        # Allow empty descriptions (users can clear descriptions)
        if len(new_description) > 200:
            await update.message.reply_text(
                f"❌ **Description Too Long**\n\nDescription cannot exceed 200 characters.\n**Current length:** {len(new_description)}\n\nPlease shorten it and try again:",
                parse_mode="Markdown"
            )
            return
        
        if user_id not in product_edit_state:
            await update.message.reply_text(
                "❌ **Edit Session Expired**\n\nPlease start editing again from the Product Manager.",
                parse_mode="Markdown"
            )
            return
        
        # Get edit session data
        edit_session = product_edit_state[user_id]
        category = edit_session['category']
        product_index = edit_session['product_index']
        
        # Load current product data from database first
        products_data = load_products_from_database()
        old_description = products_data[category][product_index].get('short_description', '')
        
        # Update product description using database helper (prevents deleted products from reappearing)
        update_product_in_database(category, product_index, {'short_description': new_description})
        
        # Clear edit state
        del product_edit_state[user_id]
        
        # Send confirmation with navigation buttons (safe Markdown)
        safe_old = old_description.replace('`', '\\`').replace('*', '\\*').replace('_', '\\_') if old_description else ''
        safe_new = new_description.replace('`', '\\`').replace('*', '\\*').replace('_', '\\_') if new_description else ''
        old_desc_display = f"`{safe_old}`" if safe_old else "*No description*"
        new_desc_display = f"`{safe_new}`" if safe_new else "*No description*"
        
        await update.message.reply_text(
            f"✅ **Product Description Updated!**\n\n"
            f"**Old Description:** {old_desc_display}\n"
            f"**New Description:** {new_desc_display}\n\n"
            f"Changes have been saved to the system.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📦 Back to Product Manager", callback_data="admin_product_manager")],
                [InlineKeyboardButton("✏️ Edit This Product", callback_data=f"edit_product_{category}_{product_index}")],
                [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
            ])
        )
        
        print(f"✅ Product description updated: '{old_description[:30]}...' -> '{new_description[:30]}...' in {category} category")
    
    async def handle_admin_custom_minimum_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle text input for admin custom minimum order amount"""
        global minimum_order_amount
        user_id = update.message.from_user.id
        
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text(
                "❌ **Access Denied**\n\nThis function is restricted to administrators only.",
                parse_mode="Markdown"
            )
            # Clear state to prevent confusion
            if user_id in admin_custom_minimum_state:
                del admin_custom_minimum_state[user_id]
            return
        
        new_minimum_text = update.message.text.strip()
        
        if not new_minimum_text:
            await update.message.reply_text(
                "❌ **Empty Amount**\n\nPlease enter a valid minimum order amount:",
                parse_mode="Markdown"
            )
            return
        
        try:
            # Parse the amount
            new_minimum = float(new_minimum_text.replace('$', ''))
            
            if new_minimum < 0:
                await update.message.reply_text(
                    f"❌ **Invalid Amount**\n\nMinimum order amount cannot be negative.\nPlease enter a positive number:",
                    parse_mode="Markdown"
                )
                return
            
            if new_minimum > 200:
                await update.message.reply_text(
                    f"❌ **Amount Too High**\n\nMinimum order amount cannot exceed $200.\n**Entered:** ${new_minimum:.2f}\n\nPlease enter a reasonable amount:",
                    parse_mode="Markdown"
                )
                return
            
            # Update the minimum order amount
            old_minimum = minimum_order_amount
            minimum_order_amount = new_minimum
            save_bot_data()  # Save changes immediately
            
            # Clear the input state
            del admin_custom_minimum_state[user_id]
            
            await update.message.reply_text(
                f"✅ **Minimum Order Amount Updated!**\n\n"
                f"**Previous:** ${old_minimum:.2f}\n"
                f"**New:** ${minimum_order_amount:.2f}\n\n"
                f"**Effect:** Users must now add at least ${minimum_order_amount:.2f} to their cart before placing an order.\n\n"
                f"**Users will be guided** with helpful messages if their cart doesn't meet this minimum.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("💲 Change Again", callback_data="admin_change_minimum")],
                    [InlineKeyboardButton("📊 View Settings", callback_data="admin_minimum_order")],
                    [InlineKeyboardButton("🔙 Back to Panel", callback_data="admin_main")]
                ])
            )
            
            print(f"💰 Admin {user_id} updated minimum order amount: ${old_minimum:.2f} -> ${minimum_order_amount:.2f}")
            
        except ValueError:
            await update.message.reply_text(
                f"❌ **Invalid Format**\n\nPlease enter a valid number.\n\n"
                f"💡 **Examples:**\n"
                f"• `25` for $25.00\n"
                f"• `32.50` for $32.50\n"
                f"• `40` for $40.00\n\n"
                f"📝 **Try again:**",
                parse_mode="Markdown"
            )
    
    async def handle_admin_tier_minimum_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle text input for admin tier minimum amount"""
        global distance_tiers
        user_id = update.message.from_user.id
        
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text(
                "❌ **Access Denied**\n\nThis function is restricted to administrators only.",
                parse_mode="Markdown"
            )
            context.user_data['awaiting_tier_minimum'] = False
            return
        
        new_minimum_text = update.message.text.strip()
        
        if not new_minimum_text:
            await update.message.reply_text(
                "❌ **Empty Amount**\n\nPlease enter a valid minimum amount:",
                parse_mode="Markdown"
            )
            return
        
        try:
            # Parse the amount
            new_minimum = float(new_minimum_text.replace('$', ''))
            
            if new_minimum < 0:
                await update.message.reply_text(
                    f"❌ **Invalid Amount**\n\nMinimum amount cannot be negative.\nPlease enter a positive number:",
                    parse_mode="Markdown"
                )
                return
            
            if new_minimum > 200:
                await update.message.reply_text(
                    f"❌ **Amount Too High**\n\nMinimum amount cannot exceed $200.\n**Entered:** ${new_minimum:.2f}\n\nPlease enter a reasonable amount:",
                    parse_mode="Markdown"
                )
                return
            
            # Get the tier range from context
            range_str = context.user_data.get('editing_tier_range')
            if range_str is None:
                await update.message.reply_text("❌ Error: Tier range not found.", parse_mode="Markdown")
                return
            
            # Update the tier minimum
            old_minimum = distance_tiers.get(range_str, 0)
            distance_tiers[range_str] = new_minimum
            save_bot_data()  # Save changes immediately
            
            # Clear the input state
            context.user_data['awaiting_tier_minimum'] = False
            del context.user_data['editing_tier_range']
            
            await update.message.reply_text(
                f"✅ **Distance Tier Updated!**\n\n"
                f"**Tier: {range_str} min drive**\n"
                f"**Previous Minimum:** ${old_minimum:.2f}\n"
                f"**New Minimum:** ${new_minimum:.2f}\n\n"
                f"Orders from addresses in this driving time range will now require a minimum of ${new_minimum:.2f}.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("📏 Edit More Tiers", callback_data="admin_edit_distance_tiers")],
                    [InlineKeyboardButton("📊 View Settings", callback_data="admin_distance_settings")],
                    [InlineKeyboardButton("🔙 Back to Panel", callback_data="admin_main")]
                ])
            )
            
            print(f"📏 Admin {user_id} updated tier '{range_str}' minimum: ${old_minimum:.2f} -> ${new_minimum:.2f}")
            
        except ValueError:
            await update.message.reply_text(
                f"❌ **Invalid Format**\n\nPlease enter a valid number.\n\n"
                f"💡 **Examples:**\n"
                f"• `30` for $30.00\n"
                f"• `45.50` for $45.50\n"
                f"• `65` for $65.00\n\n"
                f"📝 **Try again:**",
                parse_mode="Markdown"
            )
    
    async def handle_product_price_tier_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle text input for product price tier editing and adding"""
        user_id = update.message.from_user.id
        
        # CRITICAL: Admin authorization check
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text(
                "❌ **Access Denied**\n\nThis function is restricted to administrators only.",
                parse_mode="Markdown"
            )
            # Clear edit state to prevent confusion
            if user_id in product_edit_state:
                del product_edit_state[user_id]
            return
        
        # Check if user has an active edit session
        if user_id not in product_edit_state:
            await update.message.reply_text(
                "❌ **Edit Session Expired**\n\nPlease start editing again from the Product Manager.",
                parse_mode="Markdown"
            )
            return
        
        edit_session = product_edit_state[user_id]
        
        # NEW: Check if this is button-based price input (awaiting_price_input flag set)
        if edit_session.get('awaiting_price_input'):
            # Button-based price editing - user only types the price value
            price_input = update.message.text.strip()
            
            if not price_input:
                await update.message.reply_text(
                    "❌ **Empty Price**\n\nPlease enter a valid price:",
                    parse_mode="Markdown"
                )
                return
            
            # Parse price value (remove $ sign if present)
            price_str = price_input.replace('$', '').replace(',', '').strip()
            
            try:
                price_value = float(price_str)
                
                # Validate price range ($1-$500)
                if price_value < 1:
                    await update.message.reply_text(
                        "❌ **Price Too Low**\n\nPrice must be at least $1.00.\n\nPlease try again:",
                        parse_mode="Markdown"
                    )
                    return
                
                if price_value > 500:
                    await update.message.reply_text(
                        "❌ **Price Too High**\n\nPrice cannot exceed $500.00.\n\nPlease try again:",
                        parse_mode="Markdown"
                    )
                    return
                
                # Get the current price tier string
                category = edit_session['category']
                product_index = edit_session['product_index']
                tier_index = edit_session['tier_index']
                current_tier_string = edit_session['current_tier_string']
                
                # Replace the price in the existing tier string
                # Match and replace the price pattern (e.g., "$35" or "$45")
                new_tier_string = re.sub(r'\$[0-9,]+', f'${int(price_value)}', current_tier_string)
                
                # Load fresh data and update price tier using database helper (prevents deleted products from reappearing)
                products_data = load_products_from_database()
                old_tier = products_data[category][product_index]['prices'][tier_index]
                updated_prices = products_data[category][product_index]['prices'].copy()
                updated_prices[tier_index] = new_tier_string
                update_product_in_database(category, product_index, {'prices': updated_prices})
                
                # Clear edit state
                del product_edit_state[user_id]
                
                # Send success message
                safe_old = old_tier.replace('`', '\\`').replace('*', '\\*').replace('_', '\\_')
                safe_new = new_tier_string.replace('`', '\\`').replace('*', '\\*').replace('_', '\\_')
                
                await update.message.reply_text(
                    f"✅ **Price Updated!**\n\n"
                    f"**Previous:** `{safe_old}`\n"
                    f"**Updated:** `{safe_new}`\n\n"
                    f"Changes have been saved to the database.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("💰 Back to Price Editor", callback_data=f"edit_prices_{category}_{product_index}")],
                        [InlineKeyboardButton("✏️ Edit This Product", callback_data=f"edit_product_{category}_{product_index}")],
                        [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
                    ])
                )
                
                print(f"✅ Price updated via button interface: '{old_tier}' -> '{new_tier_string}' in {category}")
                return
                
            except ValueError:
                await update.message.reply_text(
                    "❌ **Invalid Price Format**\n\n"
                    "Please enter a valid number.\n\n"
                    "**Examples:**\n"
                    "• 45\n"
                    "• $45\n"
                    "• 35.50\n\n"
                    "Please try again:",
                    parse_mode="Markdown"
                )
                return
        
        # ORIGINAL TEXT-BASED FLOW: Full price tier string editing (for add_price_tier)
        new_price_tier = update.message.text.strip()
        
        if not new_price_tier:
            await update.message.reply_text(
                "❌ **Empty Price Tier**\n\nPrice tier cannot be empty. Please try again:",
                parse_mode="Markdown"
            )
            return
        
        if len(new_price_tier) > 100:
            await update.message.reply_text(
                f"❌ **Price Tier Too Long**\n\nPrice tier must be 100 characters or less.\n**Current length:** {len(new_price_tier)}\n\nPlease shorten it and try again:",
                parse_mode="Markdown"
            )
            return
        
        # Basic validation - should contain a price
        if '$' not in new_price_tier:
            await update.message.reply_text(
                f"❌ **Invalid Format**\n\nPrice tier must include a price with $ symbol.\n\n"
                f"💡 **Examples:**\n"
                f"• `8th 🎱 $45`\n"
                f"• `1pc $30`\n"
                f"• `Quarter 🪙 $85`\n\n"
                f"Please try again:",
                parse_mode="Markdown"
            )
            return
        
        # Get edit session data
        category = edit_session['category']
        product_index = edit_session['product_index']
        field = edit_session['field']
        
        if field == 'price_tier_edit':
            # Edit existing price tier
            tier_index = edit_session['tier_index']
            
            # Load fresh data and update price tier using database helper (prevents deleted products from reappearing)
            products_data = load_products_from_database()
            old_tier = products_data[category][product_index]['prices'][tier_index]
            updated_prices = products_data[category][product_index]['prices'].copy()
            updated_prices[tier_index] = new_price_tier
            update_product_in_database(category, product_index, {'prices': updated_prices})
            
            # Clear edit state
            del product_edit_state[user_id]
            
            # Send confirmation with safe Markdown
            safe_old = old_tier.replace('`', '\\`').replace('*', '\\*').replace('_', '\\_')
            safe_new = new_price_tier.replace('`', '\\`').replace('*', '\\*').replace('_', '\\_')
            
            await update.message.reply_text(
                f"✅ **Price Tier Updated!**\n\n"
                f"**Old Tier:** `{safe_old}`\n"
                f"**New Tier:** `{safe_new}`\n\n"
                f"Changes have been saved to the system.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("💰 Back to Price Editor", callback_data=f"edit_prices_{category}_{product_index}")],
                    [InlineKeyboardButton("✏️ Edit This Product", callback_data=f"edit_product_{category}_{product_index}")],
                    [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
                ])
            )
            
            print(f"✅ Price tier updated: '{old_tier}' -> '{new_price_tier}' in {category} category")
        
        elif field == 'price_tier_add':
            # Add new price tier - load fresh data from database first (prevents deleted products from reappearing)
            products_data = load_products_from_database()
            current_prices = products_data[category][product_index].get('prices', [])
            
            # Add new price tier to the list
            current_prices.append(new_price_tier)
            update_product_in_database(category, product_index, {'prices': current_prices})
            
            # Clear edit state
            del product_edit_state[user_id]
            
            # Send confirmation with safe Markdown
            safe_new = new_price_tier.replace('`', '\\`').replace('*', '\\*').replace('_', '\\_')
            
            await update.message.reply_text(
                f"✅ **New Price Tier Added!**\n\n"
                f"**Added Tier:** `{safe_new}`\n"
                f"**Total Tiers:** {len(current_prices)}\n\n"
                f"Changes have been saved to the system.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("💰 Back to Price Editor", callback_data=f"edit_prices_{category}_{product_index}")],
                    [InlineKeyboardButton("✏️ Edit This Product", callback_data=f"edit_product_{category}_{product_index}")],
                    [InlineKeyboardButton("🔙 Menu", callback_data="back_to_menu")]
                ])
            )
            
            print(f"✅ New price tier added: '{new_price_tier}' to {category} category")
    
    async def handle_combo_creation_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Legacy handler for combo creation and other workflows (now called by unified handler)"""
        user_id = update.message.from_user.id
        text = update.message.text
        print(f"🟠 DEBUG: Combo handler called by user {user_id}, text: '{text}'")
        
        # Check for product creation FIRST (high priority for admins)
        await handle_product_creation_text(update, context)
        if user_id in product_creation_sessions:
            print(f"🟢 DEBUG: Product creation handled for user {user_id}")
            return  # Product creation was handled
        
        # Check for admin notification input (includes custom alerts)
        if user_id in ADMIN_USER_IDS and (user_id in admin_custom_notification_state or user_id in custom_alert_state):
            print(f"🟢 DEBUG: Admin {user_id} in notification state, processing admin message")
            await handle_admin_custom_notification_text(update, context)
            return
        
        # Check for admin minimum order input
        if user_id in ADMIN_USER_IDS and user_id in admin_custom_minimum_state:
            print(f"🟢 DEBUG: Admin {user_id} in minimum order input state")
            await handle_admin_custom_minimum_input(update, context)
            return
        
        # Check for admin tier minimum input
        if user_id in ADMIN_USER_IDS and context.user_data.get('awaiting_tier_minimum'):
            print(f"🟢 DEBUG: Admin {user_id} in tier minimum input state")
            await handle_admin_tier_minimum_input(update, context)
            return
            
        # Check for admin menu media input (now supports file uploads)
        if user_id in ADMIN_USER_IDS and context.user_data.get('awaiting_menu_media'):
            await handle_admin_menu_media_input(update, context)
            return
            
        # Check for admin announcement input
        if user_id in ADMIN_USER_IDS and context.user_data.get('awaiting_announcement'):
            await handle_admin_announcement_input(update, context)
            return
        
        # Check for address input
        was_in_address_state = user_id in address_input_state
        print(f"🟠 DEBUG: Address input state for user {user_id}: {was_in_address_state}")
        await handle_address_input(update, context)
        if was_in_address_state:
            print(f"🟢 DEBUG: Address input was handled for user {user_id}")
            return  # Address input was handled
            
        # NEW: Check for template creation
        await handle_template_creation_message(update, context)
        if user_id in combo_template_sessions:
            return  # Template creation was handled
            
        # Legacy combo creation removed - now handled by template system
    
# Removed bundle matching function - only using combo deals now
    
    async def handle_bundle_creation_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle messages during bundle creation workflow"""
        user_id = update.effective_user.id
        
        if user_id not in bundle_creation_sessions:
            return  # Not in bundle creation mode
            
        session = bundle_creation_sessions[user_id]
        step = session['step']
        bundle_data = session['bundle_data']
        
        if step == 'name':
            bundle_data['name'] = update.message.text.strip()
            session['step'] = 'product1'
            
            # Show product selection menu
            products_data = get_products_for_user(user_id)
            if not products_data:
                await update.message.reply_text("❌ No products available. Please try again later.")
                del bundle_creation_sessions[user_id]
                return
            
            # Create product selection buttons
            product_buttons = []
            for category, items in products_data.items():
                for item in items:
                    product_name = item['original_name']
                    product_buttons.append([InlineKeyboardButton(f"{product_name}", callback_data=f"bundle_select_{product_name}")])
            
            product_buttons.append([InlineKeyboardButton("❌ Cancel Bundle", callback_data="bundle_cancel")])
            
            await update.message.reply_text(
                f"🛍️ **Create New Bundle: {bundle_data['name']}**\n\n"
                f"**Step 2:** Select the FIRST required product:\n\n"
                f"Choose a product that must be in the cart:",
                reply_markup=InlineKeyboardMarkup(product_buttons),
                parse_mode="Markdown"
            )
            
        elif step == 'discount':
            try:
                discount = float(update.message.text.strip())
                if discount <= 0:
                    await update.message.reply_text("❌ Discount must be a positive number. Please try again:")
                    return
                    
                bundle_data['discount'] = discount
                
                # Show confirmation
                products_list = " + ".join(bundle_data['products'])
                confirmation_buttons = [
                    [InlineKeyboardButton("✅ Confirm Bundle", callback_data="bundle_confirm")],
                    [InlineKeyboardButton("❌ Cancel", callback_data="bundle_cancel")]
                ]
                
                await update.message.reply_text(
                    f"🛍️ **Confirm This Bundle?**\n\n"
                    f"**Name:** {bundle_data['name']}\n"
                    f"**Required Items:** {products_list}\n"
                    f"**Discount:** ${discount:.0f} off\n\n"
                    f"When customers have all these items in their cart, they'll automatically get ${discount:.0f} off!",
                    reply_markup=InlineKeyboardMarkup(confirmation_buttons),
                    parse_mode="Markdown"
                )
                
            except ValueError:
                await update.message.reply_text("❌ Please enter a valid number (e.g., 15 for $15 off):")
    
    async def handle_bundle_selection(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle bundle product selection callbacks"""
        query = update.callback_query
        if query is None:
            return
        
        await query.answer()
        
        user_id = query.from_user.id
    
        
        if user_id not in ADMIN_USER_IDS or user_id not in bundle_creation_sessions:
            await query.edit_message_text("❌ Session expired or unauthorized.")
            return
        
        data = query.data
        session = bundle_creation_sessions[user_id]
        bundle_data = session['bundle_data']
        
        if data == "bundle_cancel":
            del bundle_creation_sessions[user_id]
            await query.edit_message_text("❌ Bundle creation cancelled.")
            return
            
        elif data == "bundle_confirm":
            # Create the bundle
            bundle_id = f"bundle_{len(active_bundles) + 1}"
            active_bundles[bundle_id] = {
                'name': bundle_data['name'],
                'products': bundle_data['products'],
                'discount': bundle_data['discount'],
                'created': datetime.now()
            }
            
            products_list = " + ".join(bundle_data['products'])
            await query.edit_message_text(
                f"✅ **Bundle Created Successfully!**\n\n"
                f"🛍️ **{bundle_data['name']}**\n"
                f"📦 **Products:** {products_list}\n"
                f"💰 **Discount:** ${bundle_data['discount']:.0f} off\n"
                f"🆔 **Bundle ID:** {bundle_id}\n\n"
                f"🎉 Customers will now automatically get this discount when they have all required items!",
                parse_mode="Markdown"
            )
            
            del bundle_creation_sessions[user_id]
            print(f"✅ Admin {user_id} created bundle '{bundle_data['name']}' with ${bundle_data['discount']} discount")
            return
            
        elif data.startswith("bundle_select_"):
            product_name = data.replace("bundle_select_", "")
            
            if session['step'] == 'product1':
                bundle_data['products'].append(product_name)
                session['step'] = 'product2'
                
                # Show products for second selection (exclude already selected)
                products_data = get_products_for_user(user_id)
                product_buttons = []
                for category, items in products_data.items():
                    for item in items:
                        item_name = item['original_name']
                        if item_name not in bundle_data['products']:
                            product_buttons.append([InlineKeyboardButton(f"{item_name}", callback_data=f"bundle_select_{item_name}")])
                
                product_buttons.append([InlineKeyboardButton("✅ Done Adding Products", callback_data="bundle_done_products")])
                product_buttons.append([InlineKeyboardButton("❌ Cancel Bundle", callback_data="bundle_cancel")])
                
                await query.edit_message_text(
                    f"🛍️ **Create Bundle: {bundle_data['name']}**\n\n"
                    f"**Step 3:** Select the SECOND product:\n\n"
                    f"✅ **Already Selected:** {product_name}\n\n"
                    f"Choose another product or click 'Done' if you only want 2 products:",
                    reply_markup=InlineKeyboardMarkup(product_buttons),
                    parse_mode="Markdown"
                )
                
            else:  # Adding additional products
                bundle_data['products'].append(product_name)
                
                # Show updated selection
                products_list = "\n".join([f"✅ {p}" for p in bundle_data['products']])
                products_data = get_products_for_user(user_id)
                product_buttons = []
                for category, items in products_data.items():
                    for item in items:
                        item_name = item['original_name']
                        if item_name not in bundle_data['products']:
                            product_buttons.append([InlineKeyboardButton(f"{item_name}", callback_data=f"bundle_select_{item_name}")])
                
                product_buttons.append([InlineKeyboardButton("✅ Done Adding Products", callback_data="bundle_done_products")])
                product_buttons.append([InlineKeyboardButton("❌ Cancel Bundle", callback_data="bundle_cancel")])
                
                await query.edit_message_text(
                    f"🛍️ **Create Bundle: {bundle_data['name']}**\n\n"
                    f"**Selected Products:**\n{products_list}\n\n"
                    f"Add another product or click 'Done':",
                    reply_markup=InlineKeyboardMarkup(product_buttons),
                    parse_mode="Markdown"
                )
                
        elif data == "bundle_done_products":
            session['step'] = 'discount'
            products_list = " + ".join(bundle_data['products'])
            
            await query.edit_message_text(
                f"🛍️ **Create Bundle: {bundle_data['name']}**\n\n"
                f"📦 **Required Products:** {products_list}\n\n"
                f"**Step 4:** How much $ discount should this combo get?\n"
                f"(e.g., type '15' for $15 off)\n\n"
                f"Type the discount amount:",
                parse_mode="Markdown"
            )

    # =================== MENU AESTHETICS COMMANDS ===================
    async def set_menu_image_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Set main menu image/GIF URL"""
        user_id = update.effective_user.id
        
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text("❌ This command is for admins only.")
            return
        
        if not context.args:
            await update.message.reply_text(
                "📷 **Set Menu Image/GIF**\n\n"
                "**Usage:** `/setmenuimage <URL>`\n\n"
                "**Example:**\n"
                "`/setmenuimage https://example.com/image.gif`\n\n"
                "💡 **Tips:**\n"
                "• Use direct image/GIF URLs\n"
                "• Supported formats: JPG, PNG, GIF\n"
                "• Recommended size: 400x300px or similar ratio",
                parse_mode="Markdown"
            )
            return
        
        global menu_image_url
        image_url = ' '.join(context.args)
        
        # Basic URL validation
        if not (image_url.startswith('http://') or image_url.startswith('https://')):
            await update.message.reply_text(
                "❌ **Invalid URL**\n\n"
                "Please provide a valid URL starting with `http://` or `https://`",
                parse_mode="Markdown"
            )
            return
        
        menu_image_url = image_url
        save_bot_data()
        
        await update.message.reply_text(
            f"✅ **Menu Image Updated!**\n\n"
            f"🖼️ **New Image URL:** {image_url}\n\n"
            f"🎨 The main menu will now display this image/GIF for all users.\n"
            f"💡 Use `/removemenuimage` to remove it.",
            parse_mode="Markdown"
        )
        
        print(f"🎨 Admin {user_id} set menu image: {image_url}")

    async def remove_menu_image_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Remove main menu image/GIF"""
        user_id = update.effective_user.id
        
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text("❌ This command is for admins only.")
            return
        
        global menu_image_url
        
        if not menu_image_url:
            await update.message.reply_text(
                "📷 **No Menu Image Set**\n\n"
                "The main menu currently doesn't have a custom image.\n"
                "Use `/setmenuimage <URL>` to add one.",
                parse_mode="Markdown"
            )
            return
        
        old_url = menu_image_url
        menu_image_url = None
        save_bot_data()
        
        await update.message.reply_text(
            f"✅ **Menu Image Removed!**\n\n"
            f"🗑️ **Removed:** {old_url}\n\n"
            f"📝 The main menu will now display without a custom image.\n"
            f"💡 Use `/setmenuimage <URL>` to add a new one.",
            parse_mode="Markdown"
        )
        
        print(f"🗑️ Admin {user_id} removed menu image: {old_url}")

    # =================== MESSAGE BOARD COMMANDS ===================
    async def set_announcement_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Set daily announcement for message board"""
        user_id = update.effective_user.id
        
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text("❌ This command is for admins only.")
            return
        
        if not context.args:
            await update.message.reply_text(
                "📢 **Set Daily Announcement**\n\n"
                "**Usage:** `/setannouncement <message>`\n\n"
                "**Example:**\n"
                "`/setannouncement 🔥 Flash Sale Today! 20% off all carts until 8 PM!`\n\n"
                "💡 **Tips:**\n"
                "• Keep it concise and clear\n"
                "• Use emojis to grab attention\n"
                "• Announcement appears at top of main menu",
                parse_mode="Markdown"
            )
            return
        
        global daily_announcements
        message = ' '.join(context.args)
        today = datetime.now().strftime('%Y-%m-%d')
        
        daily_announcements = {
            'message': message,
            'date': today,
            'enabled': True
        }
        save_bot_data()
        
        await update.message.reply_text(
            f"✅ **Announcement Posted!**\n\n"
            f"📢 **Message:** {message}\n"
            f"📅 **Date:** {today}\n\n"
            f"🎯 This announcement will appear at the top of the main menu for all users.\n"
            f"💡 Use `/removeannouncement` to remove it.",
            parse_mode="Markdown"
        )
        
        print(f"📢 Admin {user_id} set announcement: {message}")

    async def remove_announcement_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Remove daily announcement"""
        user_id = update.effective_user.id
        
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text("❌ This command is for admins only.")
            return
        
        global daily_announcements
        
        if not daily_announcements.get('enabled', False):
            await update.message.reply_text(
                "📢 **No Active Announcement**\n\n"
                "There's currently no daily announcement displayed.\n"
                "Use `/setannouncement <message>` to create one.",
                parse_mode="Markdown"
            )
            return
        
        old_message = daily_announcements.get('message', '')
        daily_announcements = {'enabled': False}
        save_bot_data()
        
        await update.message.reply_text(
            f"✅ **Announcement Removed!**\n\n"
            f"🗑️ **Removed:** {old_message}\n\n"
            f"📝 The main menu will no longer display this announcement.\n"
            f"💡 Use `/setannouncement <message>` to post a new one.",
            parse_mode="Markdown"
        )
        
        print(f"🗑️ Admin {user_id} removed announcement: {old_message}")

    async def view_announcement_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """View current announcement"""
        user_id = update.effective_user.id
        
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text("❌ This command is for admins only.")
            return
        
        global daily_announcements
        
        if not daily_announcements.get('enabled', False):
            await update.message.reply_text(
                "📢 **No Active Announcement**\n\n"
                "There's currently no daily announcement displayed.\n"
                "Use `/setannouncement <message>` to create one.",
                parse_mode="Markdown"
            )
            return
        
        message = daily_announcements.get('message', '')
        date = daily_announcements.get('date', 'Unknown')
        
        await update.message.reply_text(
            f"📢 **Current Announcement**\n\n"
            f"**Message:** {message}\n"
            f"**Posted:** {date}\n"
            f"**Status:** Active\n\n"
            f"💡 **Commands:**\n"
            f"• `/setannouncement <message>` - Update announcement\n"
            f"• `/removeannouncement` - Remove announcement",
            parse_mode="Markdown"
        )

    # =================== VERIFICATION SCREEN COMMANDS ===================
    async def set_verification_text_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Admin command to update verification screen text with current codes"""
        user_id = update.effective_user.id
        
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text("❌ This command is for admins only.")
            return
        
        # Get the message text from command
        message_parts = update.message.text.split(' ', 1)
        if len(message_parts) < 2:
            await update.message.reply_text(
                "📝 **Set Verification Text**\n\n"
                "**Usage:** `/setverifytext Current code: admin01 - Get access to TTK bot!`\n\n"
                "**Current Format:**\n"
                "🔒 **Account Verification Required**\n\n"
                "Welcome! To access the TTK Menu Bot, you need to verify your account first.\n\n"
                "**Choose an option below:**\n\n"
                "🔑 **Enter Referral Code** - [Your custom text here]\n"
                "💬 **DM Admin** - Get admin contact information\n\n"
                "❗ *Access to all bot features is restricted until verification is complete.*",
                parse_mode="Markdown"
            )
            return
        
        new_referral_info = message_parts[1]
        
        # Update database with new referral info
        try:
            with get_db_connection() as conn:
                if conn:
                    cursor = conn.cursor()
                    
                    # Update just the referral_info field
                    cursor.execute("""
                        UPDATE bot_config 
                        SET value_json = jsonb_set(
                            COALESCE(value_json, '{}'),
                            '{referral_info}',
                            %s
                        ),
                        updated_at = NOW()
                        WHERE key = 'verification_screen_text'
                    """, (Json(f"🔑 **Enter Referral Code** - {new_referral_info}"),))
                    
                    conn.commit()
                    
                    await update.message.reply_text(
                        f"✅ **Verification Text Updated!**\n\n"
                        f"🔑 **New Text:** {new_referral_info}\n\n"
                        f"📱 **Effect:** Immediate - no republishing needed!\n"
                        f"🎯 **Test:** Unverified users will see new text right away\n\n"
                        f"💡 Use `/viewverifytext` to see current text",
                        parse_mode="Markdown"
                    )
                    
                    print(f"🔑 Admin {user_id} updated verification text: {new_referral_info}")
                
        except Exception as e:
            print(f"❌ Error updating verification text: {e}")
            await update.message.reply_text(
                f"❌ **Error updating verification text**\n\n"
                f"Please try again or check logs.",
                parse_mode="Markdown"
            )

    async def view_verification_text_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Admin command to view current verification screen text"""
        user_id = update.effective_user.id
        
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text("❌ This command is for admins only.")
            return
        
        try:
            with get_db_connection() as conn:
                if conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT value_json FROM bot_config WHERE key = 'verification_screen_text'")
                    result = cursor.fetchone()
                    
                    if result and result[0]:
                        config = result[0]
                        current_text = config.get('referral_info', 'Not set')
                        
                        await update.message.reply_text(
                            f"🔑 **Current Verification Text**\n\n"
                            f"**Referral Line:** {current_text}\n\n"
                            f"**Full Preview:**\n"
                            f"🔒 **Account Verification Required**\n\n"
                            f"Welcome! To access the TTK Menu Bot, you need to verify your account first.\n\n"
                            f"**Choose an option below:**\n\n"
                            f"{current_text}\n"
                            f"💬 **DM Admin** - Get admin contact information\n\n"
                            f"❗ *Access to all bot features is restricted until verification is complete.*\n\n"
                            f"💡 **Commands:**\n"
                            f"• `/setverifytext <message>` - Update referral text\n"
                            f"• `/viewverifytext` - View current text",
                            parse_mode="Markdown"
                        )
                    else:
                        await update.message.reply_text(
                            "⚠️ **No verification text configured**\n\n"
                            "Using default text. Use `/setverifytext <message>` to customize.",
                            parse_mode="Markdown"
                        )
        except Exception as e:
            print(f"❌ Error viewing verification text: {e}")
            await update.message.reply_text(
                "❌ **Error loading verification text**\n\n"
                "Please try again or check logs.",
                parse_mode="Markdown"
            )

    
    # Admin commands
    app.add_handler(CommandHandler("admin", admin_panel_command))
    app.add_handler(CommandHandler("setregion", set_region_command))
    app.add_handler(CommandHandler("region", check_region_command))
    
    # Shop gate admin commands
    app.add_handler(CommandHandler("unlock_shop", unlock_shop_command))
    app.add_handler(CommandHandler("lock_shop", lock_shop_command))
    
    # Menu aesthetics commands
    app.add_handler(CommandHandler("setmenuimage", set_menu_image_command))
    app.add_handler(CommandHandler("removemenuimage", remove_menu_image_command))
    
    # Message board commands
    app.add_handler(CommandHandler("setannouncement", set_announcement_command))
    app.add_handler(CommandHandler("removeannouncement", remove_announcement_command))
    app.add_handler(CommandHandler("viewannouncement", view_announcement_command))
    
    # Verification screen commands
    app.add_handler(CommandHandler("setverifytext", set_verification_text_command))
    app.add_handler(CommandHandler("viewverifytext", view_verification_text_command))
    
    
    # Product management commands
    app.add_handler(CommandHandler("deleteproducts", delete_products_command))
    app.add_handler(CommandHandler("unverifyusers", unverify_all_users_command))
    
    # Verification handlers (priority registration)
    app.add_handler(CallbackQueryHandler(handle_verification_request, pattern=r'^enter_referral_code$'))
    app.add_handler(CallbackQueryHandler(handle_dm_admin, pattern=r'^dm_admin$'))
    app.add_handler(CallbackQueryHandler(handle_verification_cancel, pattern=r'^verification_cancel$'))
    app.add_handler(CallbackQueryHandler(handle_verification_back, pattern=r'^verification_back$'))
    
    # Invite friends handler
    app.add_handler(CallbackQueryHandler(handle_invite_friends, pattern=r'^invite_friends$'))
    
    # Referral reward system handlers
    app.add_handler(CallbackQueryHandler(handle_claim_reward, pattern=r'^claim_reward_[0-9]+$'))
    app.add_handler(CallbackQueryHandler(handle_view_all_rewards, pattern=r'^view_all_rewards$'))
    app.add_handler(CallbackQueryHandler(handle_copy_invite_message, pattern=r'^copy_invite_message$'))
    app.add_handler(CallbackQueryHandler(handle_referral_stats, pattern=r'^ref:view_stats$'))
    
    # Competition handlers
    app.add_handler(CallbackQueryHandler(handle_enroll_competition, pattern=r'^ref:enroll_competition$'))
    app.add_handler(CallbackQueryHandler(handle_leaderboard, pattern=r'^ref:leaderboard$'))
    
    # Text message handler (handles verification codes, template creation, product creation, address input, admin notifications, and competition enrollment)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & ~filters.UpdateType.CHANNEL_POST, handle_text_input))
    
    # Admin callback handlers (these need to be registered before the general callback handler)
    app.add_handler(CallbackQueryHandler(handle_admin_callbacks, pattern=r'^(admin_|payment_|customize_|adjust_|notif_type_|send_notif_|multi_region_|multi_select_|send_multi_notif_|delete_|kick_user_|ban_user_|unban_user_|members_page_|manual_verify_|reset_cooldown_|add_spins_|remove_spins_|confirm_add_|confirm_remove_|kick_inactive_|extend_grace_|warn_inactive_)'))
    app.add_handler(CallbackQueryHandler(handle_order_quick_actions, pattern=r'^(alert_|confirm_order_[0-9]+|order_msg_|ping_|msg_)'))
    # General menu callback handler (must be last to catch remaining callbacks)
    app.add_handler(CallbackQueryHandler(handle_menu_callback))

    # Load saved data when bot starts
    print("🔄 Loading saved data...")
    # Initialize database connection pool FIRST for optimal performance
    print("🔧 Initializing database connection pool...")
    init_connection_pool()
    # Initialize database tables SECOND (creates users, bot_config, etc.)
    print("🔧 Initializing database tables...")
    init_database_tables()
    
    # Create database indexes THIRD (performance optimization)
    print("🔧 Creating database indexes for query optimization...")
    create_database_indexes()
    
    # Load bot data AFTER tables and indexes exist
    load_bot_data()
    
    # Update ADMIN_USER_IDS from database
    global ADMIN_USER_IDS
    ADMIN_USER_IDS = get_all_admins()
    print(f"✅ Loaded {len(ADMIN_USER_IDS)} admins from database")
    
    # Backfill order tracking for existing users
    backfill_order_tracking()
    
    # Member management feature is now active - verified users persist across restarts
    
    # Set up automatic data saving every 5 minutes
    app.job_queue.run_repeating(auto_save_data, interval=300)  # 300 seconds = 5 minutes
    

    print("✅ Enhanced bot running with improved UI...")
    webhook_port = int(os.getenv('PORT', 5001))
    print(f"🌐 Webhook server available at: http://localhost:{webhook_port}/location-update")
    print(f"📍 Current region endpoint: http://localhost:{webhook_port}/current-region")
    app.run_polling()