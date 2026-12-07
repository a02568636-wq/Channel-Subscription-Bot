import os
import uuid
import html
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from pymongo import MongoClient
from datetime import datetime, timedelta
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask
from threading import Thread, Lock

# --- RENDER KEEP-ALIVE SERVER ---
app = Flask('')
@app.route('/')
def home(): return "Bot is running and healthy!"

def run_web():
    port = int(os.environ.get("PORT", 5000))
    app.run(host='0.0.0.0', port=port)

def keep_alive():
    Thread(target=run_web).start()

# --- CONFIGURATION (Environment Variables) ---
BOT_TOKEN = os.getenv('BOT_TOKEN')
MONGO_URI = os.getenv('MONGO_URI')
ADMIN_ID = int(os.getenv('ADMIN_ID'))
UPI_ID = os.getenv('UPI_ID')
CONTACT_USERNAME = (os.getenv('CONTACT_USERNAME') or '').lstrip('@')

bot = telebot.TeleBot(BOT_TOKEN)
client = MongoClient(MONGO_URI)
db = client['sub_management']
channels_col = db['channels']
users_col = db['users']
series_col = db['series']
batches_col = db['batches']

admin_states = {}
state_lock = Lock()

def esc(text):
    return html.escape(str(text or ""))

def format_duration(mins):
    m = int(mins)
    if m < 60:
        return f"{m} Min"
    elif m < 1440:
        return f"{m // 60} Hours"
    return f"{m // 1440} Days"

def get_user_batch_pricing(user_id):
    now = datetime.now().timestamp()
    active_subs = list(users_col.find({"user_id": user_id, "expiry": {"$gt": now}}))
    max_mins = 0
    for sub in active_subs:
        try:
            member = bot.get_chat_member(sub["channel_id"], user_id)
            if member.status not in ("member", "administrator", "creator"):
                continue
        except:
            continue

        m = int(sub.get("plan_mins", 0))
        if m > max_mins:
            max_mins = m

    if max_mins >= 525600:
        return 6, "365 Days VIP (₹2/ep)"
    elif max_mins >= 129600:
        return 15, "90 Days VIP (₹5/ep)"
    elif max_mins >= 43200:
        return 27, "30 Days VIP (₹9/ep)"
    elif max_mins >= 10080:
        return 36, "7 Days VIP (₹12/ep)"
    else:
        return 59, "Non-VIP"

def send_vip_plans(chat_id, ch_id):
    ch_data = channels_col.find_one({"channel_id": int(ch_id)})
    if not ch_data:
        bot.send_message(chat_id, "❌ Channel not found.")
        return

    markup = InlineKeyboardMarkup()
    for p_time, p_price in ch_data['plans'].items():
        label = format_duration(p_time)
        markup.add(InlineKeyboardButton(f"💳 {label} - ₹{p_price}", callback_data=f"select_{ch_id}_{p_time}"))

    markup.add(InlineKeyboardButton("🎬 Buy Extra Episodes (3-Ep Batch)", callback_data="ep_menu"))
    markup.add(InlineKeyboardButton("📞 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}"))

    bot.send_message(
        chat_id,
        f"Welcome!\n\nYou are joining: <b>{esc(ch_data['name'])}</b>.\n\n"
        f"Select a VIP subscription plan below, or tap <b>Buy Extra Episodes</b> for advance 3-episode packs:",
        reply_markup=markup,
        parse_mode="HTML"
    )

# --- START & ADMIN COMMANDS ---

@bot.message_handler(commands=['start'])
def start_handler(message):
    user_id = message.from_user.id
    text = message.text.split()

    if len(text) > 1:
        try:
            ch_id = int(text[1])
            send_vip_plans(message.chat.id, ch_id)
            return
        except:
            pass

    if user_id == ADMIN_ID:
        bot.send_message(
            message.chat.id,
            "✅ <b>Admin Panel Active!</b>\n\n"
            "<b>VIP Channel:</b>\n"
            "/add - Add/Edit Channel &amp; Prices\n"
            "/channels - Manage Existing Channels\n\n"
            "<b>Extra Episodes (3-Ep Batches):</b>\n"
            "/addep - Upload New 3-Episode Batch\n"
            "/manageep - View/Delete Series &amp; Batches\n"
            "/cancel - Cancel Current Upload",
            parse_mode="HTML"
        )
    else:
        markup = InlineKeyboardMarkup()
        first_ch = channels_col.find_one({})
        if first_ch:
            markup.add(InlineKeyboardButton(f"👑 Join {first_ch['name']}", callback_data=f"vip_menu_{first_ch['channel_id']}"))
        markup.add(InlineKeyboardButton("🎬 Buy Extra Episodes (3-Ep Batch)", callback_data="ep_menu"))
        markup.add(InlineKeyboardButton("📞 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}"))

        bot.send_message(
            message.chat.id,
            "🔥 <b>Welcome to Mistic Senpai VIP!</b>\n\nChoose an option below:",
            reply_markup=markup,
            parse_mode="HTML"
        )

@bot.message_handler(commands=['cancel'], func=lambda m: m.from_user.id == ADMIN_ID)
def cancel_action(message):
    with state_lock:
        admin_states.pop(ADMIN_ID, None)
    bot.send_message(ADMIN_ID, "❌ Current action cancelled.")

@bot.callback_query_handler(func=lambda call: call.data.startswith('vip_menu_'))
def cb_vip_menu(call):
    bot.answer_callback_query(call.id)
    ch_id = int(call.data.split('_')[2])
    send_vip_plans(call.message.chat.id, ch_id)

# --- VIP CHANNEL MANAGEMENT ---

@bot.message_handler(commands=['channels'], func=lambda m: m.from_user.id == ADMIN_ID)
def list_channels(message):
    markup = InlineKeyboardMarkup()
    cursor = channels_col.find({"admin_id": ADMIN_ID})
    count = 0
    for ch in cursor:
        markup.add(InlineKeyboardButton(f"Channel: {ch['name']}", callback_data=f"manage_{ch['channel_id']}"))
        count += 1

    markup.add(InlineKeyboardButton("➕ Add New Channel", callback_data="add_new"))

    if count == 0:
        bot.send_message(ADMIN_ID, "No channels found. Click below to add one.", reply_markup=markup)
    else:
        bot.send_message(ADMIN_ID, "Your Managed Channels:", reply_markup=markup)

@bot.message_handler(commands=['add'], func=lambda m: m.from_user.id == ADMIN_ID)
def add_channel_start(message):
    with state_lock:
        admin_states.pop(ADMIN_ID, None)
    msg = bot.send_message(ADMIN_ID, "Please ensure the bot is an Admin in your channel, then FORWARD any message from that channel here.")
    bot.register_next_step_handler(msg, get_plans)

@bot.callback_query_handler(func=lambda call: call.data == "add_new")
def cb_add_new(call):
    bot.answer_callback_query(call.id)
    with state_lock:
        admin_states.pop(ADMIN_ID, None)
    msg = bot.send_message(ADMIN_ID, "Please FORWARD any message from your channel here.")
    bot.register_next_step_handler(msg, get_plans)

def get_plans(message):
    if message.forward_from_chat:
        ch_id = message.forward_from_chat.id
        ch_name = message.forward_from_chat.title
        msg = bot.send_message(
            ADMIN_ID,
            f"Channel Detected: <b>{esc(ch_name)}</b>\n\nEnter plans in format (Minutes:Price):\n"
            f"<code>Min:Price, Min:Price</code>\n\n"
            f"Example:\n<code>10080:29, 43200:99, 129600:249, 525600:499</code>",
            parse_mode="HTML"
        )
        bot.register_next_step_handler(msg, finalize_channel, ch_id, ch_name)
    else:
        bot.send_message(ADMIN_ID, "❌ Error: Message was not forwarded. Use /add to try again.")

def finalize_channel(message, ch_id, ch_name):
    try:
        raw_plans = message.text.split(',')
        plans_dict = {}
        for p in raw_plans:
            t, pr = p.strip().split(':')
            plans_dict[t] = pr

        channels_col.update_one(
            {"channel_id": ch_id},
            {"$set": {"name": ch_name, "plans": plans_dict, "admin_id": ADMIN_ID}},
            upsert=True
        )
        bot_username = bot.get_me().username
        bot.send_message(
            ADMIN_ID,
            f"✅ Setup Successful!\n\nInvite Link for users:\n<code>https://t.me/{bot_username}?start={ch_id}</code>",
            parse_mode="HTML"
        )
    except:
        bot.send_message(ADMIN_ID, "❌ Invalid format. Please use <code>Min:Price, Min:Price</code>. Use /add to retry.", parse_mode="HTML")

@bot.callback_query_handler(func=lambda call: call.data.startswith('manage_'))
def manage_ch(call):
    bot.answer_callback_query(call.id)
    ch_id = int(call.data.split('_')[1])
    ch_data = channels_col.find_one({"channel_id": ch_id})
    bot_username = bot.get_me().username
    link = f"https://t.me/{bot_username}?start={ch_id}"

    bot.edit_message_text(
        f"Settings for: <b>{esc(ch_data['name'])}</b>\n\n"
        f"Your Link: <code>{link}</code>\n\n"
        f"To edit prices, use /add and forward a message from this channel again.",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML"
    )

# --- USER: VIP PAYMENT FLOW ---

@bot.callback_query_handler(func=lambda call: call.data.startswith('select_'))
def user_pays(call):
    bot.answer_callback_query(call.id)
    _, ch_id, mins = call.data.split('_')
    ch_data = channels_col.find_one({"channel_id": int(ch_id)})
    price = ch_data['plans'][mins]
    label = format_duration(mins)

    qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=300x300&data=upi://pay?pa={UPI_ID}%26am={price}%26cu=INR"

    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("📸 Send Screenshot (DM Admin)", url=f"https://t.me/{CONTACT_USERNAME}"))
    markup.add(InlineKeyboardButton("✅ I Have Paid", callback_data=f"paid_{ch_id}_{mins}"))

    caption = (
        f"📦 <b>Plan:</b> {esc(label)}\n"
        f"💰 <b>Price:</b> ₹{esc(price)}\n"
        f"📲 <b>UPI ID:</b> <code>{esc(UPI_ID)}</code>\n\n"
        f"📌 <b>Payment Steps:</b>\n"
        f"1️⃣ Scan the QR code or pay on the UPI ID above.\n"
        f"2️⃣ Send your payment screenshot to Admin DM using the button below.\n"
        f"3️⃣ Click <b>'✅ I Have Paid'</b> below for approval."
    )

    bot.send_photo(call.message.chat.id, qr_url, caption=caption, reply_markup=markup, parse_mode="HTML")

@bot.callback_query_handler(func=lambda call: call.data.startswith('paid_'))
def admin_notify(call):
    bot.answer_callback_query(call.id)
    _, ch_id, mins = call.data.split('_')
    user = call.from_user
    ch_data = channels_col.find_one({"channel_id": int(ch_id)})
    price = ch_data['plans'][mins]
    label = format_duration(mins)
    uname = f"@{user.username}" if user.username else "No Username"

    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("✅ Approve VIP", callback_data=f"app_{user.id}_{ch_id}_{mins}"))
    markup.add(InlineKeyboardButton("❌ Reject", callback_data=f"rej_{user.id}"))

    bot.send_message(
        ADMIN_ID,
        f"🔔 <b>VIP Payment Verification Required!</b>\n\n"
        f"👤 User: {esc(user.first_name)} ({esc(uname)})\n"
        f"🆔 User ID: <code>{user.id}</code>\n"
        f"📢 Channel: {esc(ch_data['name'])}\n"
        f"📦 Plan: {esc(label)}\n"
        f"💰 Price: ₹{esc(price)}\n\n"
        f"Check your DM for their payment screenshot, then Approve or Reject:",
        reply_markup=markup,
        parse_mode="HTML"
    )

    u_markup = InlineKeyboardMarkup().add(
        InlineKeyboardButton("📸 Send Screenshot (DM Admin)", url=f"https://t.me/{CONTACT_USERNAME}")
    )
    bot.send_message(
        call.message.chat.id,
        "✅ <b>Your payment request has been sent!</b>\n\n"
        "📸 Please make sure you have sent your payment screenshot to Admin DM using the button below.\n\n"
        "⏳ Once verified, your VIP channel invite link will be sent right here <b>within 12 hours</b>.",
        reply_markup=u_markup,
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith('app_') and call.from_user.id == ADMIN_ID)
def approve_now(call):
    bot.answer_callback_query(call.id)
    _, u_id, ch_id, mins = call.data.split('_')
    u_id, ch_id, mins = int(u_id), int(ch_id), int(mins)
    label = format_duration(mins)

    try:
        try:
            bot.unban_chat_member(ch_id, u_id, only_if_banned=True)
        except:
            pass

        expiry_datetime = datetime.now() + timedelta(minutes=mins)
        expiry_ts = int(expiry_datetime.timestamp())

        link = bot.create_chat_invite_link(ch_id, member_limit=1, expire_date=expiry_ts)
        users_col.update_one(
            {"user_id": u_id, "channel_id": ch_id},
            {"$set": {"expiry": expiry_datetime.timestamp(), "plan_mins": mins}},
            upsert=True
        )

        bot.send_message(
            u_id,
            f"🥳 <b>Payment Approved!</b>\n\n"
            f"📦 Subscription: {esc(label)}\n\n"
            f"🔗 Join Link: {link.invite_link}\n\n"
            f"⚠️ Note: This link is for one-time use and your access will expire in {esc(label)}.",
            parse_mode="HTML"
        )
        bot.edit_message_text(f"✅ Approved VIP user {u_id} for {label}.", call.message.chat.id, call.message.message_id)

    except Exception as e:
        bot.send_message(ADMIN_ID, f"❌ Error: {e}")

@bot.callback_query_handler(func=lambda call: call.data.startswith('rej_') and call.from_user.id == ADMIN_ID)
def reject_now(call):
    bot.answer_callback_query(call.id)
    u_id = int(call.data.split('_')[1])
    try:
        u_markup = InlineKeyboardMarkup().add(
            InlineKeyboardButton("📸 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}")
        )
        bot.send_message(
            u_id,
            "❌ Your payment could not be verified. Please send a clear payment screenshot to Admin DM.",
            reply_markup=u_markup
        )
        bot.edit_message_text(f"❌ Rejected VIP payment for user {u_id}.", call.message.chat.id, call.message.message_id)
    except Exception as e:
        bot.send_message(ADMIN_ID, f"❌ Error: {e}")

# --- ADMIN: EXTRA EPISODES (3-EPISODE BATCH) MANAGEMENT ---

@bot.message_handler(commands=['addep'], func=lambda m: m.from_user.id == ADMIN_ID)
def addep_start(message):
    with state_lock:
        admin_states.pop(ADMIN_ID, None)

    markup = InlineKeyboardMarkup()
    for s in series_col.find({}):
        markup.add(InlineKeyboardButton(f"📺 {s['name']}", callback_data=f"addep_s_{s['series_id']}"))
    markup.add(InlineKeyboardButton("➕ Add New Series", callback_data="addep_newseries"))

    bot.send_message(ADMIN_ID, "🎬 <b>Upload 3-Episode Batch</b>\n\nSelect a Series or add a new one:", reply_markup=markup, parse_mode="HTML")

@bot.callback_query_handler(func=lambda call: call.data == "addep_newseries" and call.from_user.id == ADMIN_ID)
def cb_addep_newseries(call):
    bot.answer_callback_query(call.id)
    with state_lock:
        admin_states[ADMIN_ID] = {"step": "new_series_name"}
    bot.send_message(ADMIN_ID, "✍️ Nayi Series ka naam likh kar bhejo (Example: <code>Soul Land</code>):", parse_mode="HTML")

@bot.callback_query_handler(func=lambda call: call.data.startswith('addep_s_') and call.from_user.id == ADMIN_ID)
def cb_addep_select_series(call):
    bot.answer_callback_query(call.id)
    s_id = call.data.split('_')[2]
    s_data = series_col.find_one({"series_id": s_id})
    if not s_data:
        bot.send_message(ADMIN_ID, "❌ Series not found.")
        return

    with state_lock:
        admin_states[ADMIN_ID] = {
            "step": "batch_name",
            "series_id": s_id,
            "series_name": s_data['name']
        }
    bot.send_message(
        ADMIN_ID,
        f"📺 Series: <b>{esc(s_data['name'])}</b>\n\n✍️ Ab 3-Episode Batch ka naam likh kar bhejo (Example: <code>Ep 11 - 13</code>):",
        parse_mode="HTML"
    )

@bot.message_handler(commands=['manageep'], func=lambda m: m.from_user.id == ADMIN_ID)
def manage_episodes(message):
    series_list = list(series_col.find({}))
    if not series_list:
        bot.send_message(ADMIN_ID, "Abhi koi series upload nahi hui hai. Upload karne ke liye /addep use karo.")
        return

    markup = InlineKeyboardMarkup()
    for s in series_list:
        b_count = batches_col.count_documents({"series_id": s['series_id']})
        markup.add(InlineKeyboardButton(f"📺 {s['name']} ({b_count} batches)", callback_data=f"mgms_{s['series_id']}"))
    bot.send_message(ADMIN_ID, "🗂 <b>Manage Series &amp; Batches:</b>", reply_markup=markup, parse_mode="HTML")

@bot.callback_query_handler(func=lambda call: call.data.startswith('mgms_') and call.from_user.id == ADMIN_ID)
def cb_manage_series(call):
    bot.answer_callback_query(call.id)
    s_id = call.data.split('_')[1]
    s_data = series_col.find_one({"series_id": s_id})
    if not s_data:
        bot.edit_message_text("❌ Series already deleted.", call.message.chat.id, call.message.message_id)
        return

    batches = list(batches_col.find({"series_id": s_id}))
    markup = InlineKeyboardMarkup()
    for b in batches:
        markup.add(InlineKeyboardButton(f"🗑 Delete: {b['batch_name']}", callback_data=f"delb_{b['batch_id']}"))
    markup.add(InlineKeyboardButton("❌ Delete Entire Series", callback_data=f"dels_{s_id}"))

    bot.edit_message_text(
        f"📺 <b>{esc(s_data['name'])}</b>\n\nKisi batch ko delete karne ke liye uspe tap karo:",
        call.message.chat.id,
        call.message.message_id,
        reply_markup=markup,
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith('delb_') and call.from_user.id == ADMIN_ID)
def cb_delete_batch(call):
    bot.answer_callback_query(call.id)
    b_id = call.data.split('_')[1]
    b_data = batches_col.find_one({"batch_id": b_id})
    if b_data:
        batches_col.delete_one({"batch_id": b_id})
        bot.edit_message_text(f"✅ Deleted batch: {b_data['series_name']} - {b_data['batch_name']}", call.message.chat.id, call.message.message_id)
    else:
        bot.edit_message_text("❌ Batch already deleted.", call.message.chat.id, call.message.message_id)

@bot.callback_query_handler(func=lambda call: call.data.startswith('dels_') and call.from_user.id == ADMIN_ID)
def cb_delete_series(call):
    bot.answer_callback_query(call.id)
    s_id = call.data.split('_')[1]
    s_data = series_col.find_one({"series_id": s_id})
    if s_data:
        batches_col.delete_many({"series_id": s_id})
        series_col.delete_one({"series_id": s_id})
        bot.edit_message_text(f"✅ Deleted series & all its batches: {s_data['name']}", call.message.chat.id, call.message.message_id)
    else:
        bot.edit_message_text("❌ Series already deleted.", call.message.chat.id, call.message.message_id)

# --- USER: BUY EXTRA EPISODES FLOW ---

def show_series_menu(chat_id, user_id, edit_msg_id=None):
    price, tier_label = get_user_batch_pricing(user_id)
    series_list = list(series_col.find({}))

    markup = InlineKeyboardMarkup()
    available = 0
    for s in series_list:
        if batches_col.count_documents({"series_id": s['series_id']}) > 0:
            markup.add(InlineKeyboardButton(f"📺 {s['name']}", callback_data=f"eps_{s['series_id']}"))
            available += 1

    if available == 0:
        text = "🎬 <b>Extra Episodes</b>\n\nAbhi koi advance episode batch upload nahi hua hai. Jaldi hi new batches aayenge!"
        if edit_msg_id:
            bot.edit_message_text(text, chat_id, edit_msg_id, parse_mode="HTML")
        else:
            bot.send_message(chat_id, text, parse_mode="HTML")
        return

    vip_tip = "\n💡 <i>Tip: Join VIP Membership to get 3-episode batches starting from just ₹6!</i>" if price == 59 else ""
    text = (
        f"🎬 <b>Buy Extra Episodes (3-Episode Batches)</b>\n\n"
        f"🏷 <b>Your Plan:</b> {esc(tier_label)}\n"
        f"💰 <b>Your Price:</b> ₹{price} per 3-Episode Batch"
        f"{vip_tip}\n\n"
        f"👇 Select a Series below:"
    )

    if edit_msg_id:
        bot.edit_message_text(text, chat_id, edit_msg_id, reply_markup=markup, parse_mode="HTML")
    else:
        bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")

@bot.callback_query_handler(func=lambda call: call.data == "ep_menu")
def cb_ep_menu(call):
    bot.answer_callback_query(call.id)
    show_series_menu(call.message.chat.id, call.from_user.id)

@bot.callback_query_handler(func=lambda call: call.data == "ep_menu_back")
def cb_ep_menu_back(call):
    bot.answer_callback_query(call.id)
    show_series_menu(call.message.chat.id, call.from_user.id, edit_msg_id=call.message.message_id)

@bot.callback_query_handler(func=lambda call: call.data.startswith('eps_'))
def cb_select_series(call):
    bot.answer_callback_query(call.id)
    s_id = call.data.split('_')[1]
    s_data = series_col.find_one({"series_id": s_id})
    if not s_data:
        bot.send_message(call.message.chat.id, "❌ Series not found.")
        return

    price, tier_label = get_user_batch_pricing(call.from_user.id)
    batches = list(batches_col.find({"series_id": s_id}))

    markup = InlineKeyboardMarkup()
    for b in batches:
        markup.add(InlineKeyboardButton(f"📦 {b['batch_name']} — ₹{price}", callback_data=f"epb_{b['batch_id']}"))
    markup.add(InlineKeyboardButton("⬅️ Back to Series", callback_data="ep_menu_back"))

    bot.edit_message_text(
        f"📺 <b>Series:</b> {esc(s_data['name'])}\n"
        f"🏷 <b>Your Tier:</b> {esc(tier_label)}\n\n"
        f"👇 Select a 3-Episode Batch to buy:",
        call.message.chat.id,
        call.message.message_id,
        reply_markup=markup,
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith('epb_'))
def cb_buy_batch(call):
    bot.answer_callback_query(call.id)
    b_id = call.data.split('_')[1]
    b_data = batches_col.find_one({"batch_id": b_id})
    if not b_data:
        bot.send_message(call.message.chat.id, "❌ This episode batch is no longer available.")
        return

    price, tier_label = get_user_batch_pricing(call.from_user.id)
    qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=300x300&data=upi://pay?pa={UPI_ID}%26am={price}%26cu=INR"

    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("📸 Send Screenshot (DM Admin)", url=f"https://t.me/{CONTACT_USERNAME}"))
    markup.add(InlineKeyboardButton("✅ I Have Paid", callback_data=f"eppaid_{b_id}"))

    caption = (
        f"📺 <b>Series:</b> {esc(b_data['series_name'])}\n"
        f"📦 <b>Batch:</b> {esc(b_data['batch_name'])} (3 Episodes)\n"
        f"🏷 <b>Your Plan:</b> {esc(tier_label)}\n"
        f"💰 <b>Price:</b> ₹{price}\n"
        f"📲 <b>UPI ID:</b> <code>{esc(UPI_ID)}</code>\n\n"
        f"📌 <b>Payment Steps:</b>\n"
        f"1️⃣ Scan the QR code or pay on the UPI ID above.\n"
        f"2️⃣ Send your payment screenshot to Admin DM using the button below.\n"
        f"3️⃣ Click <b>'✅ I Have Paid'</b> below for approval."
    )

    bot.send_photo(call.message.chat.id, qr_url, caption=caption, reply_markup=markup, parse_mode="HTML")

@bot.callback_query_handler(func=lambda call: call.data.startswith('eppaid_'))
def cb_ep_paid(call):
    bot.answer_callback_query(call.id)
    b_id = call.data.split('_')[1]
    b_data = batches_col.find_one({"batch_id": b_id})
    if not b_data:
        bot.send_message(call.message.chat.id, "❌ Batch not found.")
        return

    user = call.from_user
    price, tier_label = get_user_batch_pricing(user.id)
    uname = f"@{user.username}" if user.username else "No Username"

    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("✅ Approve & Send 3 Episodes", callback_data=f"epapp_{user.id}_{b_id}"))
    markup.add(InlineKeyboardButton("❌ Reject", callback_data=f"eprej_{user.id}_{b_id}"))

    bot.send_message(
        ADMIN_ID,
        f"🎬 <b>Episode Batch Payment Verification!</b>\n\n"
        f"👤 User: {esc(user.first_name)} ({esc(uname)})\n"
        f"🆔 User ID: <code>{user.id}</code>\n"
        f"📺 Series: {esc(b_data['series_name'])}\n"
        f"📦 Batch: {esc(b_data['batch_name'])} (3 Episodes)\n"
        f"🏷 Tier: {esc(tier_label)}\n"
        f"💰 Price: ₹{price}\n\n"
        f"DM me screenshot check karke Approve ya Reject karo:",
        reply_markup=markup,
        parse_mode="HTML"
    )

    u_markup = InlineKeyboardMarkup().add(
        InlineKeyboardButton("📸 Send Screenshot (DM Admin)", url=f"https://t.me/{CONTACT_USERNAME}")
    )
    bot.send_message(
        call.message.chat.id,
        "✅ <b>Your payment request has been sent!</b>\n\n"
        "📸 Please make sure you have sent your payment screenshot to Admin DM using the button below.\n\n"
        "⏳ Once verified, your 3 episodes will be delivered right here <b>within 12 hours</b>.",
        reply_markup=u_markup,
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith('epapp_') and call.from_user.id == ADMIN_ID)
def cb_ep_approve(call):
    bot.answer_callback_query(call.id)
    _, u_id, b_id = call.data.split('_')
    u_id = int(u_id)
    b_data = batches_col.find_one({"batch_id": b_id})
    if not b_data:
        bot.send_message(ADMIN_ID, "❌ Batch database me nahi mila (shayad delete ho gaya).")
        return

    try:
        bot.send_message(
            u_id,
            f"🥳 <b>Payment Approved!</b>\n\n"
            f"📺 <b>Series:</b> {esc(b_data['series_name'])}\n"
            f"📦 <b>Batch:</b> {esc(b_data['batch_name'])}\n\n"
            f"🎬 Sending your 3 episodes below...",
            parse_mode="HTML"
        )

        for idx, f in enumerate(b_data['files'], start=1):
            cap = f.get('caption') or f"{b_data['series_name']} | {b_data['batch_name']} (File {idx}/3)"
            if f['type'] == 'video':
                bot.send_video(u_id, f['file_id'], caption=cap, protect_content=True)
            else:
                bot.send_document(u_id, f['file_id'], caption=cap, protect_content=True)

        bot.edit_message_text(
            f"✅ Approved & sent 3 episodes ({b_data['series_name']} - {b_data['batch_name']}) to user {u_id}.",
            call.message.chat.id,
            call.message.message_id
        )
    except Exception as e:
        bot.send_message(ADMIN_ID, f"❌ Error sending episodes: {e}")

@bot.callback_query_handler(func=lambda call: call.data.startswith('eprej_') and call.from_user.id == ADMIN_ID)
def cb_ep_reject(call):
    bot.answer_callback_query(call.id)
    _, u_id, b_id = call.data.split('_')
    u_id = int(u_id)
    try:
        u_markup = InlineKeyboardMarkup().add(
            InlineKeyboardButton("📸 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}")
        )
        bot.send_message(
            u_id,
            "❌ Your episode batch payment could not be verified. Please send a clear payment screenshot to Admin DM.",
            reply_markup=u_markup
        )
        bot.edit_message_text(f"❌ Rejected episode payment for user {u_id}.", call.message.chat.id, call.message.message_id)
    except Exception as e:
        bot.send_message(ADMIN_ID, f"❌ Error: {e}")

# --- ADMIN STATE HANDLERS (FOR /addep) ---

@bot.message_handler(
    func=lambda m: m.from_user.id == ADMIN_ID and ADMIN_ID in admin_states and not (m.text or '').startswith('/'),
    content_types=['text']
)
def handle_admin_text_state(message):
    with state_lock:
        state = admin_states.get(ADMIN_ID)
        if not state:
            return
        step = state.get("step")

        if step == "new_series_name":
            s_name = message.text.strip()
            s_id = uuid.uuid4().hex[:8]
            series_col.insert_one({"series_id": s_id, "name": s_name})
            admin_states[ADMIN_ID] = {
                "step": "batch_name",
                "series_id": s_id,
                "series_name": s_name
            }
            bot.send_message(
                ADMIN_ID,
                f"✅ Series <b>{esc(s_name)}</b> created!\n\n✍️ Ab 3-Episode Batch ka naam likh kar bhejo (Example: <code>Ep 11 - 13</code>):",
                parse_mode="HTML"
            )

        elif step == "batch_name":
            b_name = message.text.strip()
            admin_states[ADMIN_ID] = {
                "step": "upload_videos",
                "series_id": state["series_id"],
                "series_name": state["series_name"],
                "batch_name": b_name,
                "files": []
            }
            bot.send_message(
                ADMIN_ID,
                f"📦 Batch: <b>{esc(state['series_name'])} — {esc(b_name)}</b>\n\n"
                f"📤 Ab is batch ke <b>3 episode videos</b> yahan bhejo ya forward karo (1, 2, 3 order me).\n\n"
                f"Cancel karne ke liye /cancel bhejo.",
                parse_mode="HTML"
            )

@bot.message_handler(
    func=lambda m: m.from_user.id == ADMIN_ID and ADMIN_ID in admin_states,
    content_types=['video', 'document']
)
def handle_admin_video_upload(message):
    with state_lock:
        state = admin_states.get(ADMIN_ID)
        if not state or state.get("step") != "upload_videos":
            return

        if message.video:
            file_info = {
                "file_id": message.video.file_id,
                "type": "video",
                "caption": message.caption or "",
                "msg_id": message.message_id
            }
        elif message.document:
            file_info = {
                "file_id": message.document.file_id,
                "type": "document",
                "caption": message.caption or "",
                "msg_id": message.message_id
            }
        else:
            return

        state["files"].append(file_info)
        count = len(state["files"])

        if count < 3:
            bot.send_message(ADMIN_ID, f"✅ Episode {count}/3 saved! Ab next episode bhejo.")
        else:
            files_sorted = sorted(state["files"][:3], key=lambda x: x["msg_id"])
            clean_files = [{"file_id": f["file_id"], "type": f["type"], "caption": f["caption"]} for f in files_sorted]
            b_id = uuid.uuid4().hex[:8]
            batches_col.insert_one({
                "batch_id": b_id,
                "series_id": state["series_id"],
                "series_name": state["series_name"],
                "batch_name": state["batch_name"],
                "files": clean_files,
                "created_at": datetime.now().timestamp()
            })
            s_name = state["series_name"]
            b_name = state["batch_name"]
            admin_states.pop(ADMIN_ID, None)

            bot.send_message(
                ADMIN_ID,
                f"🎉 <b>3-Episode Batch Saved!</b>\n\n"
                f"📺 Series: {esc(s_name)}\n"
                f"📦 Batch: {esc(b_name)}\n"
                f"🎬 Episodes: 3/3\n\n"
                f"Ab audience bot me jakar ise buy kar sakti hai!",
                parse_mode="HTML"
            )

# --- AUTOMATE KICKING EXPIRED VIP USERS ---

def kick_expired_users():
    now = datetime.now().timestamp()
    expired_users = users_col.find({"expiry": {"$lte": now}})
    bot_username = bot.get_me().username

    for user in expired_users:
        try:
            bot.ban_chat_member(user['channel_id'], user['user_id'])
            bot.unban_chat_member(user['channel_id'], user['user_id'])

            rejoin_url = f"https://t.me/{bot_username}?start={user['channel_id']}"
            markup = InlineKeyboardMarkup().add(InlineKeyboardButton("🔄 Re-join / Renew", url=rejoin_url))

            bot.send_message(
                user['user_id'],
                "⚠️ Your VIP subscription has expired.\n\nTo join again or renew, please click the button below:",
                reply_markup=markup
            )
            users_col.delete_one({"_id": user['_id']})
        except:
            pass

# --- STARTUP ---
if __name__ == '__main__':
    keep_alive()
    scheduler = BackgroundScheduler()
    scheduler.add_job(kick_expired_users, 'interval', minutes=1)
    scheduler.start()
    bot.remove_webhook()
    print("Bot is running...")
    bot.infinity_polling(timeout=20, long_polling_timeout=10)
