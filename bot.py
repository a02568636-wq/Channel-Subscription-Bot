import os
import uuid
import html
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from pymongo import MongoClient, ReturnDocument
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
ep_requests_col = db['ep_requests']
wallets_col = db['wallets']
wallet_requests_col = db['wallet_requests']

admin_states = {}
state_lock = Lock()
wallet_lock = Lock()

# --- PLAN TIER CONFIG (Single place to edit pricing & limits) ---
NON_VIP_BATCH_PRICE = 59

# Outside India (USA / BD / PK) Amazon.in Gift Card VIP Plans (Round INR figures)
# Format: (plan_mins, gift_card_inr, label, is_best_value)
INTL_VIP_PLANS = [
    (43200, 100, "30 Days", False),
    (129600, 250, "90 Days", False),
    (525600, 500, "365 Days", True),
]

# Amazon.in Gift Card Wallet Top-Up Packs (INR)
WALLET_TOPUP_AMOUNTS = [100, 250, 500]

def get_tier_config(plan_mins):
    m = int(plan_mins or 0)
    if m >= 525600:
        return {"plan_name": "365 Days VIP", "price": 6, "per_ep": 2, "limit": None}   # Unlimited
    elif m >= 129600:
        return {"plan_name": "90 Days VIP", "price": 15, "per_ep": 5, "limit": 15}
    elif m >= 43200:
        return {"plan_name": "30 Days VIP", "price": 27, "per_ep": 9, "limit": 8}
    elif m >= 10080:
        return {"plan_name": "7 Days VIP", "price": 36, "per_ep": 12, "limit": 3}
    return {"plan_name": "Non-VIP", "price": NON_VIP_BATCH_PRICE, "per_ep": None, "limit": 0}

def esc(text):
    return html.escape(str(text or ""))

def format_duration(mins):
    m = int(mins)
    if m < 60:
        return f"{m} Min"
    elif m < 1440:
        return f"{m // 60} Hours"
    return f"{m // 1440} Days"

def get_wallet_balance(user_id):
    doc = wallets_col.find_one({"user_id": int(user_id)})
    return int(doc.get("balance", 0)) if doc else 0

def format_quota_line(info):
    if not info["is_vip"]:
        return ""
    if info["limit"] is None:
        return "🎟 <b>Discounted Batches Left:</b> Unlimited ♾️\n"
    pending_note = f" ({info['pending']} pending)" if info["pending"] > 0 else ""
    return f"🎟 <b>Discounted Batches Left:</b> {info['remaining']}/{info['limit']}{pending_note}\n"

def get_user_batch_info(user_id):
    now = datetime.now().timestamp()
    active_subs = list(users_col.find({"user_id": user_id, "expiry": {"$gt": now}}))
    best_sub = None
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
            best_sub = sub

    first_ch = channels_col.find_one({})
    fallback_ch_id = first_ch["channel_id"] if first_ch else None

    if not best_sub or max_mins < 10080:
        return {
            "is_vip": False,
            "is_discounted": False,
            "quota_exhausted": False,
            "price": NON_VIP_BATCH_PRICE,
            "tier_label": "Non-VIP",
            "plan_name": "Non-VIP",
            "limit": 0,
            "used": 0,
            "pending": 0,
            "remaining": 0,
            "sub_id": None,
            "cycle_id": None,
            "channel_id": fallback_ch_id
        }

    # Ensure legacy VIP docs also have cycle_id & discounted_batches_used
    cycle_id = best_sub.get("cycle_id")
    if not cycle_id:
        cycle_id = uuid.uuid4().hex[:8]
        users_col.update_one(
            {"_id": best_sub["_id"]},
            {"$set": {
                "cycle_id": cycle_id,
                "discounted_batches_used": int(best_sub.get("discounted_batches_used", 0))
            }}
        )

    cfg = get_tier_config(max_mins)
    limit = cfg["limit"]
    approved_used = int(best_sub.get("discounted_batches_used", 0))
    pending_count = ep_requests_col.count_documents({
        "user_id": user_id,
        "sub_id": best_sub["_id"],
        "cycle_id": cycle_id,
        "is_discounted": True,
        "status": "pending"
    })

    if limit is None:
        return {
            "is_vip": True,
            "is_discounted": True,
            "quota_exhausted": False,
            "price": cfg["price"],
            "tier_label": f"{cfg['plan_name']} (₹{cfg['per_ep']}/ep)",
            "plan_name": cfg["plan_name"],
            "limit": None,
            "used": approved_used,
            "pending": pending_count,
            "remaining": None,
            "sub_id": best_sub["_id"],
            "cycle_id": cycle_id,
            "channel_id": best_sub["channel_id"]
        }

    remaining = max(0, limit - (approved_used + pending_count))
    if remaining > 0:
        return {
            "is_vip": True,
            "is_discounted": True,
            "quota_exhausted": False,
            "price": cfg["price"],
            "tier_label": f"{cfg['plan_name']} (₹{cfg['per_ep']}/ep)",
            "plan_name": cfg["plan_name"],
            "limit": limit,
            "used": approved_used,
            "pending": pending_count,
            "remaining": remaining,
            "sub_id": best_sub["_id"],
            "cycle_id": cycle_id,
            "channel_id": best_sub["channel_id"]
        }

    # Discount quota reached -> switch to Non-VIP price & show upgrade option
    return {
        "is_vip": True,
        "is_discounted": False,
        "quota_exhausted": True,
        "price": NON_VIP_BATCH_PRICE,
        "tier_label": f"{cfg['plan_name']} (Discount Limit Reached)",
        "plan_name": cfg["plan_name"],
        "limit": limit,
        "used": approved_used,
        "pending": pending_count,
        "remaining": 0,
        "sub_id": best_sub["_id"],
        "cycle_id": cycle_id,
        "channel_id": best_sub["channel_id"]
    }

def send_vip_plans(chat_id, ch_id):
    ch_data = channels_col.find_one({"channel_id": int(ch_id)})
    if not ch_data:
        bot.send_message(chat_id, "❌ Channel not found.")
        return

    markup = InlineKeyboardMarkup()
    sorted_plans = sorted(ch_data['plans'].items(), key=lambda item: int(item[0]))
    for p_time, p_price in sorted_plans:
        label = format_duration(p_time)
        if int(p_time) >= 525600:
            btn_text = f"👑 {label} - ₹{p_price} (Best Value)"
        else:
            btn_text = f"💳 {label} - ₹{p_price}"
        markup.add(InlineKeyboardButton(btn_text, callback_data=f"select_{ch_id}_{p_time}"))

    markup.add(InlineKeyboardButton("🌍 Outside India (USA / BD / PK)", callback_data=f"intl_menu_{ch_id}"))
    markup.add(InlineKeyboardButton("🎬 Buy Extra Episodes (3-Ep Batch)", callback_data="ep_menu"))
    markup.add(InlineKeyboardButton("📞 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}"))

    bot.send_message(
        chat_id,
        f"👑 <b>Welcome to {esc(ch_data['name'])}!</b>\n\n"
        f"🎬 <b>VIP Extra 3-Episode Batch Benefits:</b>\n"
        f"• <b>7 Days VIP</b> — ₹36/batch (Max 3 Batches)\n"
        f"• <b>30 Days VIP</b> — ₹27/batch (Max 8 Batches)\n"
        f"• <b>90 Days VIP</b> — ₹15/batch (Max 15 Batches)\n"
        f"• <b>365 Days VIP</b> — ₹6/batch (Unlimited ♾️)\n\n"
        f"👇 Select a VIP plan (India UPI) or tap <b>Outside India</b> for Amazon.in Gift Card:",
        reply_markup=markup,
        parse_mode="HTML"
    )

def send_intl_plans(chat_id, ch_id=None, edit_msg_id=None):
    if ch_id is not None:
        ch_data = channels_col.find_one({"channel_id": int(ch_id)})
    else:
        ch_data = channels_col.find_one({})

    if not ch_data:
        bot.send_message(chat_id, "❌ Channel not found.")
        return

    actual_ch_id = ch_data["channel_id"]
    markup = InlineKeyboardMarkup()
    for p_mins, gc_inr, label, is_best in INTL_VIP_PLANS:
        if is_best:
            btn_text = f"👑 {label} VIP — ₹{gc_inr} Gift Card (Best Value)"
        else:
            btn_text = f"🎁 {label} VIP — ₹{gc_inr} Gift Card"
        markup.add(InlineKeyboardButton(btn_text, callback_data=f"intl_sel_{actual_ch_id}_{p_mins}_{gc_inr}"))

    markup.add(InlineKeyboardButton("💰 Add Wallet Balance (For Extra Episodes)", callback_data="wallet_menu"))
    markup.add(InlineKeyboardButton("🇮🇳 Indian UPI Plans", callback_data=f"vip_menu_{actual_ch_id}"))
    markup.add(InlineKeyboardButton("📞 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}"))

    text = (
        f"🌍 <b>Outside India Payment (USA / BD / PK)</b>\n\n"
        f"UPI only works in India. If you are outside India, you can join <b>{esc(ch_data['name'])}</b> "
        f"using an <b>Amazon.in (India) E-Gift Card</b>!\n\n"
        f"🎁 <b>International VIP Plans (Amazon.in INR Gift Card):</b>\n"
        f"• <b>30 Days VIP</b> — ₹100 Gift Card (Max 8 discounted batches)\n"
        f"• <b>90 Days VIP</b> — ₹250 Gift Card (Max 15 discounted batches)\n"
        f"• <b>365 Days VIP</b> — ₹500 Gift Card (Unlimited ♾️ batches)\n\n"
        f"💰 <b>Buying Extra 3-Episode Batches?</b>\n"
        f"Tap <b>Add Wallet Balance</b> below to top up ₹100 / ₹250 / ₹500 via Amazon.in Gift Card — "
        f"then unlock any 3-episode batch <b>instantly</b> from your Wallet!\n\n"
        f"⚠️ <b>Important:</b> Only <b>Amazon.in (India / INR)</b> Gift Cards work — <i>Amazon.com (USD) cards will NOT work!</i>\n\n"
        f"👇 Select an option below:"
    )

    if edit_msg_id:
        bot.edit_message_text(text, chat_id, edit_msg_id, reply_markup=markup, parse_mode="HTML")
    else:
        bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")

def show_wallet_menu(chat_id, user_id, edit_msg_id=None):
    bal = get_wallet_balance(user_id)
    info = get_user_batch_info(user_id)
    first_ch = channels_col.find_one({})

    markup = InlineKeyboardMarkup()
    for amt in WALLET_TOPUP_AMOUNTS:
        markup.add(InlineKeyboardButton(f"🎁 Add ₹{amt} Balance (₹{amt} Gift Card)", callback_data=f"wtop_sel_{amt}"))

    markup.add(InlineKeyboardButton("🎬 Buy Extra Episodes (Use Wallet)", callback_data="ep_menu"))
    if first_ch:
        markup.add(InlineKeyboardButton("🌍 International VIP Plans", callback_data=f"intl_menu_{first_ch['channel_id']}"))
    markup.add(InlineKeyboardButton("📞 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}"))

    quota_line = format_quota_line(info)
    text = (
        f"💰 <b>Bot Wallet (For Extra 3-Episode Batches)</b>\n\n"
        f"💵 <b>Your Wallet Balance:</b> ₹{bal}\n"
        f"🏷 <b>Your Plan:</b> {esc(info['tier_label'])}\n"
        f"{quota_line}"
        f"🎬 <b>Batch Price for You:</b> ₹{info['price']} per 3-Episode Batch\n\n"
        f"✨ <b>How Wallet Works (Outside India):</b>\n"
        f"1️⃣ Top up your Wallet once using an <b>Amazon.in (India / INR) E-Gift Card</b> (₹100 / ₹250 / ₹500).\n"
        f"2️⃣ Once Admin redeems &amp; approves, balance is added to your Wallet.\n"
        f"3️⃣ Buy any 3-Episode Batch anytime with <b>1 tap &amp; instant auto-delivery</b>!\n\n"
        f"⚠️ <i>Only Amazon.in (India / INR) E-Gift Cards work — Amazon.com (USD) cards will NOT work!</i>\n\n"
        f"👇 Choose a Wallet top-up pack below:"
    )

    if edit_msg_id:
        bot.edit_message_text(text, chat_id, edit_msg_id, reply_markup=markup, parse_mode="HTML")
    else:
        bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")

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
            "/cancel - Cancel Current Upload\n\n"
            "<b>Wallet Management:</b>\n"
            "/addbal &lt;user_id&gt; &lt;amount&gt; - Add/Adjust Wallet Balance\n"
            "/checkbal &lt;user_id&gt; - Check User Wallet Balance",
            parse_mode="HTML"
        )
    else:
        markup = InlineKeyboardMarkup()
        first_ch = channels_col.find_one({})
        if first_ch:
            markup.add(InlineKeyboardButton(f"👑 Join {first_ch['name']}", callback_data=f"vip_menu_{first_ch['channel_id']}"))
            markup.add(InlineKeyboardButton("🌍 Outside India (USA / BD / PK)", callback_data=f"intl_menu_{first_ch['channel_id']}"))
        markup.add(InlineKeyboardButton("🎬 Buy Extra Episodes (3-Ep Batch)", callback_data="ep_menu"))
        markup.add(InlineKeyboardButton("📞 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}"))

        bot.send_message(
            message.chat.id,
            "🔥 <b>Welcome to Mistic Senpai VIP!</b>\n\nChoose an option below:",
            reply_markup=markup,
            parse_mode="HTML"
        )

@bot.message_handler(commands=['wallet'])
def wallet_cmd(message):
    show_wallet_menu(message.chat.id, message.from_user.id)

@bot.message_handler(commands=['addbal'], func=lambda m: m.from_user.id == ADMIN_ID)
def admin_add_balance(message):
    parts = message.text.split()
    if len(parts) != 3:
        bot.send_message(
            ADMIN_ID,
            "Usage: <code>/addbal USER_ID AMOUNT</code>\nExample: <code>/addbal 123456789 100</code> (deduct karne ke liye negative amount daalo, jaise <code>-50</code>)",
            parse_mode="HTML"
        )
        return
    try:
        u_id = int(parts[1])
        amt = int(parts[2])
    except ValueError:
        bot.send_message(ADMIN_ID, "❌ User ID aur Amount numbers hone chahiye.")
        return

    with wallet_lock:
        current = get_wallet_balance(u_id)
        new_bal = max(0, current + amt)
        wallets_col.update_one(
            {"user_id": u_id},
            {"$set": {"balance": new_bal, "updated_at": datetime.now().timestamp()}},
            upsert=True
        )

    bot.send_message(
        ADMIN_ID,
        f"✅ Wallet updated for user <code>{u_id}</code>\n"
        f"Change: {'+' if amt >= 0 else ''}{amt}\n"
        f"New Balance: <b>₹{new_bal}</b>",
        parse_mode="HTML"
    )
    if amt > 0:
        try:
            u_markup = InlineKeyboardMarkup().add(
                InlineKeyboardButton("🎬 Buy Extra Episodes Now", callback_data="ep_menu")
            )
            bot.send_message(
                u_id,
                f"💰 <b>₹{amt} Added to Your Bot Wallet!</b>\n\n"
                f"💵 <b>New Wallet Balance:</b> ₹{new_bal}\n\n"
                f"Tap below to unlock 3-Episode Batches instantly:",
                reply_markup=u_markup,
                parse_mode="HTML"
            )
        except:
            pass

@bot.message_handler(commands=['checkbal'], func=lambda m: m.from_user.id == ADMIN_ID)
def admin_check_balance(message):
    parts = message.text.split()
    if len(parts) != 2:
        bot.send_message(ADMIN_ID, "Usage: <code>/checkbal USER_ID</code>", parse_mode="HTML")
        return
    try:
        u_id = int(parts[1])
    except ValueError:
        bot.send_message(ADMIN_ID, "❌ Invalid User ID.")
        return
    bal = get_wallet_balance(u_id)
    bot.send_message(ADMIN_ID, f"💰 User <code>{u_id}</code> Wallet Balance: <b>₹{bal}</b>", parse_mode="HTML")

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

# --- INTERNATIONAL (AMAZON.IN GIFT CARD) VIP FLOW ---

@bot.callback_query_handler(func=lambda call: call.data.startswith('intl_menu_'))
def cb_intl_menu(call):
    bot.answer_callback_query(call.id)
    ch_id = int(call.data.split('_')[2])
    send_intl_plans(call.message.chat.id, ch_id)

@bot.callback_query_handler(func=lambda call: call.data.startswith('intl_sel_'))
def cb_intl_select(call):
    bot.answer_callback_query(call.id)
    _, _, ch_id, mins, gc_inr = call.data.split('_')
    ch_data = channels_col.find_one({"channel_id": int(ch_id)})
    if not ch_data:
        bot.send_message(call.message.chat.id, "❌ Channel not found.")
        return

    label = format_duration(mins)
    cfg = get_tier_config(mins)
    if cfg["limit"] is None:
        batch_perk = f"₹{cfg['price']}/batch (Unlimited ♾️)"
    elif cfg["limit"] > 0:
        batch_perk = f"₹{cfg['price']}/batch (Max {cfg['limit']} Batches)"
    else:
        batch_perk = f"₹{NON_VIP_BATCH_PRICE}/batch"

    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("📩 Send Gift Card Code (DM Admin)", url=f"https://t.me/{CONTACT_USERNAME}"))
    markup.add(InlineKeyboardButton("✅ I Have Sent Gift Card Code", callback_data=f"intl_paid_{ch_id}_{mins}_{gc_inr}"))
    markup.add(InlineKeyboardButton("⬅️ Back to International Plans", callback_data=f"intl_menu_{ch_id}"))

    bot.send_message(
        call.message.chat.id,
        f"🌍 <b>International VIP Payment</b>\n\n"
        f"📦 <b>Plan:</b> {esc(label)} VIP\n"
        f"🎁 <b>Gift Card Required:</b> Amazon.in (India) E-Gift Card — <b>₹{esc(gc_inr)} INR</b>\n"
        f"🎟 <b>Extra Batch Perk:</b> {esc(batch_perk)}\n\n"
        f"⚠️ <b>IMPORTANT:</b> Buy only <b>Amazon.in (India / INR)</b> E-Gift Card. <i>Amazon.com (USD) cards cannot be redeemed in India!</i>\n\n"
        f"📌 <b>Payment Steps:</b>\n"
        f"1️⃣ Buy a <b>₹{esc(gc_inr)} Amazon Pay E-Gift Card (India)</b> from <b>amazon.in</b> (using International Visa/Mastercard) or trusted sites like SEAGM / Coinsbee.\n"
        f"2️⃣ Send the <b>14-character Claim Code</b> to Admin DM using the button below.\n"
        f"3️⃣ Tap <b>'✅ I Have Sent Gift Card Code'</b> below for approval.",
        reply_markup=markup,
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith('intl_paid_'))
def cb_intl_paid(call):
    bot.answer_callback_query(call.id)
    _, _, ch_id, mins, gc_inr = call.data.split('_')
    user = call.from_user
    ch_data = channels_col.find_one({"channel_id": int(ch_id)})
    if not ch_data:
        bot.send_message(call.message.chat.id, "❌ Channel not found.")
        return

    label = format_duration(mins)
    uname = f"@{user.username}" if user.username else "No Username"

    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("✅ Approve VIP (After Redeem)", callback_data=f"app_{user.id}_{ch_id}_{mins}"))
    markup.add(InlineKeyboardButton("❌ Reject", callback_data=f"intl_rej_{user.id}"))

    bot.send_message(
        ADMIN_ID,
        f"🌍 <b>International VIP Verification (Amazon.in Gift Card)!</b>\n\n"
        f"👤 User: {esc(user.first_name)} ({esc(uname)})\n"
        f"🆔 User ID: <code>{user.id}</code>\n"
        f"📢 Channel: {esc(ch_data['name'])}\n"
        f"📦 Plan: {esc(label)} VIP\n"
        f"🎁 Gift Card Value: <b>₹{esc(gc_inr)} (Amazon.in INR)</b>\n\n"
        f"⚠️ <b>Note:</b> Pehle apne Amazon app me claim code <b>REDEEM</b> karke ₹{esc(gc_inr)} balance add hone do, uske baad hi Approve dabao:",
        reply_markup=markup,
        parse_mode="HTML"
    )

    u_markup = InlineKeyboardMarkup().add(
        InlineKeyboardButton("📩 Send Gift Card Code (DM Admin)", url=f"https://t.me/{CONTACT_USERNAME}")
    )
    bot.send_message(
        call.message.chat.id,
        "✅ <b>Your Gift Card verification request has been sent!</b>\n\n"
        "📩 Please make sure you have sent your <b>Amazon.in (INR) Gift Card claim code</b> to Admin DM using the button below.\n\n"
        "⏳ Once redeemed &amp; verified, your VIP channel invite link will be sent right here <b>within 12 hours</b>.",
        reply_markup=u_markup,
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith('intl_rej_') and call.from_user.id == ADMIN_ID)
def cb_intl_reject(call):
    bot.answer_callback_query(call.id)
    u_id = int(call.data.split('_')[2])
    try:
        u_markup = InlineKeyboardMarkup().add(
            InlineKeyboardButton("📩 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}")
        )
        bot.send_message(
            u_id,
            "❌ Your Amazon.in Gift Card code could not be verified (invalid, already used, or not an Amazon.in INR card). Please contact Admin DM.",
            reply_markup=u_markup
        )
        bot.edit_message_text(f"❌ Rejected International Gift Card payment for user {u_id}.", call.message.chat.id, call.message.message_id)
    except Exception as e:
        bot.send_message(ADMIN_ID, f"❌ Error: {e}")

# --- BOT WALLET TOP-UP FLOW (AMAZON.IN GIFT CARD) ---

@bot.callback_query_handler(func=lambda call: call.data == "wallet_menu")
def cb_wallet_menu(call):
    bot.answer_callback_query(call.id)
    show_wallet_menu(call.message.chat.id, call.from_user.id)

@bot.callback_query_handler(func=lambda call: call.data.startswith('wtop_sel_'))
def cb_wallet_topup_select(call):
    bot.answer_callback_query(call.id)
    amt = int(call.data.split('_')[2])
    if amt not in WALLET_TOPUP_AMOUNTS:
        bot.send_message(call.message.chat.id, "❌ Invalid top-up amount.")
        return

    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("📩 Send Gift Card Code (DM Admin)", url=f"https://t.me/{CONTACT_USERNAME}"))
    markup.add(InlineKeyboardButton("✅ I Have Sent Gift Card Code", callback_data=f"wtop_paid_{amt}"))
    markup.add(InlineKeyboardButton("⬅️ Back to Wallet", callback_data="wallet_menu"))

    bot.send_message(
        call.message.chat.id,
        f"💰 <b>Wallet Top-Up — ₹{amt}</b>\n\n"
        f"🎁 <b>Gift Card Required:</b> Amazon.in (India) E-Gift Card — <b>₹{amt} INR</b>\n"
        f"💵 <b>Wallet Credit You Get:</b> ₹{amt} (Use anytime for Extra 3-Episode Batches)\n\n"
        f"⚠️ <b>IMPORTANT:</b> Buy only <b>Amazon.in (India / INR)</b> E-Gift Card. <i>Amazon.com (USD) cards cannot be redeemed in India!</i>\n\n"
        f"📌 <b>Steps:</b>\n"
        f"1️⃣ Buy a <b>₹{amt} Amazon Pay E-Gift Card (India)</b> from <b>amazon.in</b> (International Visa/Mastercard) or trusted sites like SEAGM / Coinsbee.\n"
        f"2️⃣ Send the <b>14-character Claim Code</b> to Admin DM using the button below.\n"
        f"3️⃣ Tap <b>'✅ I Have Sent Gift Card Code'</b> below for approval.",
        reply_markup=markup,
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith('wtop_paid_'))
def cb_wallet_topup_paid(call):
    bot.answer_callback_query(call.id)
    amt = int(call.data.split('_')[2])
    if amt not in WALLET_TOPUP_AMOUNTS:
        bot.send_message(call.message.chat.id, "❌ Invalid top-up amount.")
        return

    user = call.from_user

    existing_pending = wallet_requests_col.find_one({
        "user_id": user.id,
        "status": "pending"
    })
    if existing_pending:
        bot.send_message(
            call.message.chat.id,
            f"⏳ You already have a pending Wallet Top-Up request (₹{existing_pending['amount']}). Please wait for Admin verification."
        )
        return

    req_id = uuid.uuid4().hex[:10]
    wallet_requests_col.insert_one({
        "req_id": req_id,
        "user_id": user.id,
        "amount": amt,
        "status": "pending",
        "created_at": datetime.now().timestamp()
    })

    uname = f"@{user.username}" if user.username else "No Username"
    cur_bal = get_wallet_balance(user.id)

    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton(f"✅ Approve & Add ₹{amt}", callback_data=f"wapp_{req_id}"))
    markup.add(InlineKeyboardButton("❌ Reject", callback_data=f"wrej_{req_id}"))

    bot.send_message(
        ADMIN_ID,
        f"💰 <b>Wallet Top-Up Verification (Amazon.in Gift Card)!</b>\n\n"
        f"👤 User: {esc(user.first_name)} ({esc(uname)})\n"
        f"🆔 User ID: <code>{user.id}</code>\n"
        f"💵 Current Wallet Balance: ₹{cur_bal}\n"
        f"🎁 Top-Up Gift Card: <b>₹{amt} (Amazon.in INR)</b>\n\n"
        f"⚠️ <b>Note:</b> Pehle apne Amazon app me claim code <b>REDEEM</b> karke ₹{amt} balance add hone do, uske baad hi Approve dabao:",
        reply_markup=markup,
        parse_mode="HTML"
    )

    u_markup = InlineKeyboardMarkup().add(
        InlineKeyboardButton("📩 Send Gift Card Code (DM Admin)", url=f"https://t.me/{CONTACT_USERNAME}")
    )
    bot.send_message(
        call.message.chat.id,
        f"✅ <b>Your ₹{amt} Wallet Top-Up request has been sent!</b>\n\n"
        f"📩 Please make sure you have sent your <b>Amazon.in (INR) Gift Card claim code</b> to Admin DM using the button below.\n\n"
        f"⏳ Once redeemed &amp; verified (<b>within 12 hours</b>), ₹{amt} will be credited to your Bot Wallet!",
        reply_markup=u_markup,
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith('wapp_') and call.from_user.id == ADMIN_ID)
def cb_wallet_approve(call):
    bot.answer_callback_query(call.id)
    req_id = call.data.split('_')[1]
    req = wallet_requests_col.find_one_and_update(
        {"req_id": req_id, "status": "pending"},
        {"$set": {"status": "approved", "processed_at": datetime.now().timestamp()}}
    )
    if not req:
        existing = wallet_requests_col.find_one({"req_id": req_id})
        st = existing["status"] if existing else "not found"
        bot.send_message(ADMIN_ID, f"⚠️ Wallet request already processed ({st}).")
        return

    u_id = req["user_id"]
    amt = int(req["amount"])

    with wallet_lock:
        updated = wallets_col.find_one_and_update(
            {"user_id": u_id},
            {"$inc": {"balance": amt}, "$set": {"updated_at": datetime.now().timestamp()}},
            upsert=True,
            return_document=ReturnDocument.AFTER
        )
        new_bal = int(updated["balance"])

    try:
        u_markup = InlineKeyboardMarkup().add(
            InlineKeyboardButton("🎬 Buy Extra Episodes Now", callback_data="ep_menu")
        )
        bot.send_message(
            u_id,
            f"🥳 <b>Wallet Top-Up Approved!</b>\n\n"
            f"➕ <b>Added:</b> ₹{amt}\n"
            f"💰 <b>New Wallet Balance:</b> ₹{new_bal}\n\n"
            f"Tap below to unlock any 3-Episode Batch instantly from your Wallet:",
            reply_markup=u_markup,
            parse_mode="HTML"
        )
        bot.edit_message_text(
            f"✅ Approved Wallet Top-Up: Added ₹{amt} to user {u_id} (New Balance: ₹{new_bal}).",
            call.message.chat.id,
            call.message.message_id
        )
    except Exception as e:
        bot.send_message(ADMIN_ID, f"✅ Balance ₹{amt} added (New Balance: ₹{new_bal}), but failed to message user {u_id}: {e}")

@bot.callback_query_handler(func=lambda call: call.data.startswith('wrej_') and call.from_user.id == ADMIN_ID)
def cb_wallet_reject(call):
    bot.answer_callback_query(call.id)
    req_id = call.data.split('_')[1]
    req = wallet_requests_col.find_one_and_update(
        {"req_id": req_id, "status": "pending"},
        {"$set": {"status": "rejected", "processed_at": datetime.now().timestamp()}}
    )
    if not req:
        bot.send_message(ADMIN_ID, "⚠️ Wallet request already processed.")
        return

    u_id = req["user_id"]
    try:
        u_markup = InlineKeyboardMarkup().add(
            InlineKeyboardButton("📩 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}")
        )
        bot.send_message(
            u_id,
            "❌ Your Amazon.in Gift Card code for Wallet Top-Up could not be verified (invalid, already used, or not an Amazon.in INR card). Please contact Admin DM.",
            reply_markup=u_markup
        )
        bot.edit_message_text(f"❌ Rejected Wallet Top-Up (₹{req['amount']}) for user {u_id}.", call.message.chat.id, call.message.message_id)
    except Exception as e:
        bot.send_message(ADMIN_ID, f"❌ Error: {e}")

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

# --- USER: VIP PAYMENT FLOW (INDIA UPI) ---

@bot.callback_query_handler(func=lambda call: call.data.startswith('select_'))
def user_pays(call):
    bot.answer_callback_query(call.id)
    _, ch_id, mins = call.data.split('_')
    ch_data = channels_col.find_one({"channel_id": int(ch_id)})
    price = ch_data['plans'][mins]
    label = format_duration(mins)
    cfg = get_tier_config(mins)

    if cfg["limit"] is None:
        batch_perk = f"₹{cfg['price']}/batch (Unlimited ♾️)"
    elif cfg["limit"] > 0:
        batch_perk = f"₹{cfg['price']}/batch (Max {cfg['limit']} Batches)"
    else:
        batch_perk = f"₹{NON_VIP_BATCH_PRICE}/batch"

    qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=300x300&data=upi://pay?pa={UPI_ID}%26am={price}%26cu=INR"

    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("📸 Send Screenshot (DM Admin)", url=f"https://t.me/{CONTACT_USERNAME}"))
    markup.add(InlineKeyboardButton("✅ I Have Paid", callback_data=f"paid_{ch_id}_{mins}"))

    caption = (
        f"📦 <b>Plan:</b> {esc(label)} VIP\n"
        f"💰 <b>Price:</b> ₹{esc(price)}\n"
        f"🎟 <b>Extra Batch Perk:</b> {esc(batch_perk)}\n"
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
    cfg = get_tier_config(mins)

    try:
        try:
            bot.unban_chat_member(ch_id, u_id, only_if_banned=True)
        except:
            pass

        expiry_datetime = datetime.now() + timedelta(minutes=mins)
        expiry_ts = int(expiry_datetime.timestamp())
        new_cycle_id = uuid.uuid4().hex[:8]

        link = bot.create_chat_invite_link(ch_id, member_limit=1, expire_date=expiry_ts)
        users_col.update_one(
            {"user_id": u_id, "channel_id": ch_id},
            {"$set": {
                "expiry": expiry_datetime.timestamp(),
                "plan_mins": mins,
                "discounted_batches_used": 0,
                "cycle_id": new_cycle_id
            }},
            upsert=True
        )

        if cfg["limit"] is None:
            quota_msg = f"🎟 <b>Extra Batch Benefit:</b> ₹{cfg['price']}/batch (Unlimited ♾️)\n\n"
        elif cfg["limit"] > 0:
            quota_msg = f"🎟 <b>Extra Batch Benefit:</b> ₹{cfg['price']}/batch (Max {cfg['limit']} Batches)\n\n"
        else:
            quota_msg = ""

        bot.send_message(
            u_id,
            f"🥳 <b>Payment Approved!</b>\n\n"
            f"📦 <b>Subscription:</b> {esc(label)} VIP\n"
            f"{quota_msg}"
            f"🔗 <b>Join Link:</b> {link.invite_link}\n\n"
            f"⚠️ Note: This link is for one-time use and your access will expire in {esc(label)}. "
            f"(If you are already in the channel, your upgraded plan &amp; batch quota are now active!)",
            parse_mode="HTML"
        )
        bot.edit_message_text(f"✅ Approved VIP user {u_id} for {label} (Batch quota reset).", call.message.chat.id, call.message.message_id)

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
    info = get_user_batch_info(user_id)
    bal = get_wallet_balance(user_id)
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

    if info["channel_id"]:
        if info["quota_exhausted"]:
            markup.add(InlineKeyboardButton("⬆️ Upgrade VIP Plan (Unlock More Batches)", callback_data=f"vip_menu_{info['channel_id']}"))
        elif not info["is_vip"]:
            markup.add(InlineKeyboardButton("👑 Join VIP for Heavy Discount", callback_data=f"vip_menu_{info['channel_id']}"))

    wallet_btn_label = f"💰 My Wallet (₹{bal}) — Top Up" if bal > 0 else "🌍 Wallet Top-Up (Outside India Gift Card)"
    markup.add(InlineKeyboardButton(wallet_btn_label, callback_data="wallet_menu"))

    quota_line = format_quota_line(info)
    wallet_line = f"💰 <b>Wallet Balance:</b> ₹{bal}\n" if bal > 0 else ""

    if info["quota_exhausted"]:
        tip_line = "\n⚠️ <i>Your discounted batch limit for this plan is used up. Buy at ₹59 or upgrade your VIP plan for more discounted batches!</i>"
    elif not info["is_vip"]:
        tip_line = "\n💡 <i>Tip: Join VIP Membership to get 3-episode batches starting from just ₹6!</i>"
    else:
        tip_line = ""

    text = (
        f"🎬 <b>Buy Extra Episodes (3-Episode Batches)</b>\n\n"
        f"🏷 <b>Your Plan:</b> {esc(info['tier_label'])}\n"
        f"{quota_line}"
        f"{wallet_line}"
        f"💰 <b>Your Price:</b> ₹{info['price']} per 3-Episode Batch"
        f"{tip_line}\n\n"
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

    info = get_user_batch_info(call.from_user.id)
    bal = get_wallet_balance(call.from_user.id)
    batches = list(batches_col.find({"series_id": s_id}))

    markup = InlineKeyboardMarkup()
    for b in batches:
        markup.add(InlineKeyboardButton(f"📦 {b['batch_name']} — ₹{info['price']}", callback_data=f"epb_{b['batch_id']}"))
    if info["quota_exhausted"] and info["channel_id"]:
        markup.add(InlineKeyboardButton("⬆️ Upgrade VIP Plan", callback_data=f"vip_menu_{info['channel_id']}"))
    markup.add(InlineKeyboardButton("⬅️ Back to Series", callback_data="ep_menu_back"))

    quota_line = format_quota_line(info)
    wallet_line = f"💰 <b>Wallet Balance:</b> ₹{bal}\n" if bal > 0 else ""

    bot.edit_message_text(
        f"📺 <b>Series:</b> {esc(s_data['name'])}\n"
        f"🏷 <b>Your Tier:</b> {esc(info['tier_label'])}\n"
        f"{quota_line}"
        f"{wallet_line}\n"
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

    info = get_user_batch_info(call.from_user.id)
    price = info["price"]
    bal = get_wallet_balance(call.from_user.id)
    qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=300x300&data=upi://pay?pa={UPI_ID}%26am={price}%26cu=INR"

    markup = InlineKeyboardMarkup()
    if bal >= price:
        markup.add(InlineKeyboardButton(f"⚡ Pay ₹{price} from Wallet (Instant Delivery)", callback_data=f"wpay_{b_id}_{price}"))
    markup.add(InlineKeyboardButton("📸 Send Screenshot (DM Admin)", url=f"https://t.me/{CONTACT_USERNAME}"))
    markup.add(InlineKeyboardButton("✅ I Have Paid (UPI)", callback_data=f"eppaid_{b_id}_{price}"))
    if bal < price:
        topup_label = f"💰 Top-Up Wallet (Bal: ₹{bal} | Gift Card)" if bal > 0 else "🌍 Outside India? Top-Up Wallet (Gift Card)"
        markup.add(InlineKeyboardButton(topup_label, callback_data="wallet_menu"))
    if info["quota_exhausted"] and info["channel_id"]:
        markup.add(InlineKeyboardButton("⬆️ Upgrade VIP for Discount", callback_data=f"vip_menu_{info['channel_id']}"))

    quota_line = format_quota_line(info)
    wallet_line = f"💵 <b>Your Wallet Balance:</b> ₹{bal}\n" if bal > 0 else ""

    if bal >= price:
        wallet_tip = f"⚡ <b>Have Wallet Balance?</b> Tap <b>'Pay ₹{price} from Wallet'</b> below for instant auto-delivery!\n\n"
    else:
        wallet_tip = ""

    caption = (
        f"📺 <b>Series:</b> {esc(b_data['series_name'])}\n"
        f"📦 <b>Batch:</b> {esc(b_data['batch_name'])} (3 Episodes)\n"
        f"🏷 <b>Your Plan:</b> {esc(info['tier_label'])}\n"
        f"{quota_line}"
        f"{wallet_line}"
        f"💰 <b>Price:</b> ₹{price}\n"
        f"📲 <b>UPI ID:</b> <code>{esc(UPI_ID)}</code>\n\n"
        f"{wallet_tip}"
        f"📌 <b>India UPI Steps:</b>\n"
        f"1️⃣ Scan the QR code or pay on the UPI ID above.\n"
        f"2️⃣ Send your payment screenshot to Admin DM using the button below.\n"
        f"3️⃣ Click <b>'✅ I Have Paid (UPI)'</b> below for approval."
    )

    bot.send_photo(call.message.chat.id, qr_url, caption=caption, reply_markup=markup, parse_mode="HTML")

@bot.callback_query_handler(func=lambda call: call.data.startswith('wpay_'))
def cb_wallet_pay_batch(call):
    bot.answer_callback_query(call.id)
    parts = call.data.split('_')
    b_id = parts[1]
    quoted_price = int(parts[2]) if len(parts) > 2 else None
    user = call.from_user

    b_data = batches_col.find_one({"batch_id": b_id})
    if not b_data:
        bot.send_message(call.message.chat.id, "❌ This episode batch is no longer available.")
        return

    now = datetime.now().timestamp()
    req_id = uuid.uuid4().hex[:10]
    quota_incremented = False

    with wallet_lock:
        # Guard against accidental double-tap within 20 seconds
        recent = ep_requests_col.find_one({
            "user_id": user.id,
            "batch_id": b_id,
            "payment_method": "wallet",
            "status": "approved",
            "created_at": {"$gt": now - 20}
        })
        if recent:
            bot.send_message(call.message.chat.id, "⏳ This batch was just unlocked from your Wallet! Check your episodes above.")
            return

        info = get_user_batch_info(user.id)
        price = info["price"]

        # Block bypass if discounted quota ran out after old message was opened
        if quoted_price is not None and quoted_price != price:
            warn_markup = InlineKeyboardMarkup()
            if info["channel_id"]:
                warn_markup.add(InlineKeyboardButton("⬆️ Upgrade VIP Plan", callback_data=f"vip_menu_{info['channel_id']}"))
            warn_markup.add(InlineKeyboardButton("🎬 Back to Extra Episodes", callback_data="ep_menu"))
            bot.send_message(
                call.message.chat.id,
                f"⚠️ <b>Price Updated!</b>\n\n"
                f"Your discounted batch quota is now full (or your VIP status changed). "
                f"Current price for this batch is <b>₹{price}</b>.\n\n"
                f"Please select the batch again to view the updated price, or upgrade your VIP plan.",
                reply_markup=warn_markup,
                parse_mode="HTML"
            )
            return

        # Atomic wallet deduction only if sufficient balance
        updated_wallet = wallets_col.find_one_and_update(
            {"user_id": user.id, "balance": {"$gte": price}},
            {"$inc": {"balance": -price}, "$set": {"updated_at": now}},
            return_document=ReturnDocument.AFTER
        )
        if not updated_wallet:
            cur_bal = get_wallet_balance(user.id)
            topup_markup = InlineKeyboardMarkup().add(
                InlineKeyboardButton("💰 Top-Up Wallet", callback_data="wallet_menu")
            )
            bot.send_message(
                call.message.chat.id,
                f"❌ <b>Insufficient Wallet Balance!</b>\n\n"
                f"💰 Needed: ₹{price}\n"
                f"💵 Your Balance: ₹{cur_bal}\n\n"
                f"Please top up your Wallet using an Amazon.in Gift Card:",
                reply_markup=topup_markup,
                parse_mode="HTML"
            )
            return

        new_bal = int(updated_wallet["balance"])

        # Increment VIP discounted batch counter immediately inside lock
        if info["is_discounted"] and info["sub_id"]:
            users_col.update_one(
                {"_id": info["sub_id"], "cycle_id": info["cycle_id"]},
                {"$inc": {"discounted_batches_used": 1}}
            )
            quota_incremented = True

        ep_requests_col.insert_one({
            "req_id": req_id,
            "user_id": user.id,
            "batch_id": b_id,
            "series_name": b_data['series_name'],
            "batch_name": b_data['batch_name'],
            "price": price,
            "tier_label": info["tier_label"],
            "is_discounted": info["is_discounted"],
            "sub_id": info["sub_id"],
            "cycle_id": info["cycle_id"],
            "payment_method": "wallet",
            "status": "approved",
            "created_at": now,
            "processed_at": now
        })

    # Disable old pay buttons on the QR message so user doesn't accidentally double-tap
    try:
        bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
    except:
        pass

    # Deliver all 3 episodes immediately; auto-refund if Telegram send fails
    try:
        bot.send_message(
            user.id,
            f"⚡ <b>Wallet Payment Successful!</b>\n\n"
            f"📺 <b>Series:</b> {esc(b_data['series_name'])}\n"
            f"📦 <b>Batch:</b> {esc(b_data['batch_name'])}\n"
            f"💸 <b>Paid:</b> ₹{price} (from Wallet)\n"
            f"💰 <b>Remaining Wallet Balance:</b> ₹{new_bal}\n\n"
            f"🎬 Sending your 3 episodes below...",
            parse_mode="HTML"
        )

        for idx, f in enumerate(b_data['files'], start=1):
            cap = f.get('caption') or f"{b_data['series_name']} | {b_data['batch_name']} (File {idx}/3)"
            if f['type'] == 'video':
                bot.send_video(user.id, f['file_id'], caption=cap, protect_content=True)
            else:
                bot.send_document(user.id, f['file_id'], caption=cap, protect_content=True)

        uname = f"@{user.username}" if user.username else "No Username"
        bot.send_message(
            ADMIN_ID,
            f"⚡ <b>Auto Wallet Purchase Delivered!</b>\n\n"
            f"👤 User: {esc(user.first_name)} ({esc(uname)})\n"
            f"🆔 User ID: <code>{user.id}</code>\n"
            f"📺 Series: {esc(b_data['series_name'])}\n"
            f"📦 Batch: {esc(b_data['batch_name'])}\n"
            f"💸 Deducted: ₹{price} | Remaining Wallet: ₹{new_bal}",
            parse_mode="HTML"
        )
    except Exception as e:
        # Rollback wallet & quota on delivery failure
        with wallet_lock:
            wallets_col.update_one(
                {"user_id": user.id},
                {"$inc": {"balance": price}, "$set": {"updated_at": datetime.now().timestamp()}}
            )
            if quota_incremented and info["sub_id"]:
                users_col.update_one(
                    {"_id": info["sub_id"], "cycle_id": info["cycle_id"]},
                    {"$inc": {"discounted_batches_used": -1}}
                )
            ep_requests_col.update_one({"req_id": req_id}, {"$set": {"status": "failed"}})
        bot.send_message(
            call.message.chat.id,
            "❌ Delivery failed due to a temporary Telegram error. Your Wallet balance has been automatically refunded. Please try again or contact Admin."
        )
        bot.send_message(ADMIN_ID, f"❌ Wallet auto-delivery failed for user {user.id} (auto-refunded ₹{price}): {e}")

@bot.callback_query_handler(func=lambda call: call.data.startswith('eppaid_'))
def cb_ep_paid(call):
    bot.answer_callback_query(call.id)
    parts = call.data.split('_')
    b_id = parts[1]
    quoted_price = int(parts[2]) if len(parts) > 2 else None

    b_data = batches_col.find_one({"batch_id": b_id})
    if not b_data:
        bot.send_message(call.message.chat.id, "❌ Batch not found.")
        return

    user = call.from_user

    # Prevent duplicate pending requests for the same batch
    existing_pending = ep_requests_col.find_one({
        "user_id": user.id,
        "batch_id": b_id,
        "status": "pending"
    })
    if existing_pending:
        bot.send_message(
            call.message.chat.id,
            "⏳ Your payment request for this batch is already pending verification. Please wait for Admin approval."
        )
        return

    info = get_user_batch_info(user.id)

    # Block bypass if discounted slots ran out after old QR was opened
    if quoted_price is not None and quoted_price != info["price"]:
        warn_markup = InlineKeyboardMarkup()
        if info["channel_id"]:
            warn_markup.add(InlineKeyboardButton("⬆️ Upgrade VIP Plan", callback_data=f"vip_menu_{info['channel_id']}"))
        warn_markup.add(InlineKeyboardButton("🎬 Back to Extra Episodes", callback_data="ep_menu"))
        bot.send_message(
            call.message.chat.id,
            f"⚠️ <b>Price Updated!</b>\n\n"
            f"Your discounted batch quota is now full (or your VIP status changed). "
            f"Current price for this batch is <b>₹{info['price']}</b>.\n\n"
            f"Please select the batch again to get the updated QR code, or upgrade your VIP plan for more discounted batches.",
            reply_markup=warn_markup,
            parse_mode="HTML"
        )
        return

    req_id = uuid.uuid4().hex[:10]
    ep_requests_col.insert_one({
        "req_id": req_id,
        "user_id": user.id,
        "batch_id": b_id,
        "series_name": b_data['series_name'],
        "batch_name": b_data['batch_name'],
        "price": info["price"],
        "tier_label": info["tier_label"],
        "is_discounted": info["is_discounted"],
        "sub_id": info["sub_id"],
        "cycle_id": info["cycle_id"],
        "payment_method": "upi",
        "status": "pending",
        "created_at": datetime.now().timestamp()
    })

    uname = f"@{user.username}" if user.username else "No Username"
    if info["is_discounted"]:
        if info["limit"] is None:
            admin_quota_line = "🎟 Quota: Unlimited ♾️\n"
        else:
            used_with_this = info["used"] + info["pending"] + 1
            admin_quota_line = f"🎟 Quota: {used_with_this}/{info['limit']} (including this request)\n"
    elif info["quota_exhausted"]:
        admin_quota_line = f"🎟 Quota: {info['limit']}/{info['limit']} used (Paying Non-VIP ₹{NON_VIP_BATCH_PRICE})\n"
    else:
        admin_quota_line = ""

    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("✅ Approve & Send 3 Episodes", callback_data=f"epapp_{req_id}"))
    markup.add(InlineKeyboardButton("❌ Reject", callback_data=f"eprej_{req_id}"))

    bot.send_message(
        ADMIN_ID,
        f"🎬 <b>Episode Batch Payment Verification!</b>\n\n"
        f"👤 User: {esc(user.first_name)} ({esc(uname)})\n"
        f"🆔 User ID: <code>{user.id}</code>\n"
        f"📺 Series: {esc(b_data['series_name'])}\n"
        f"📦 Batch: {esc(b_data['batch_name'])} (3 Episodes)\n"
        f"🏷 Tier: {esc(info['tier_label'])}\n"
        f"{admin_quota_line}"
        f"💰 Price: ₹{info['price']}\n\n"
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
    parts = call.data.split('_')

    # New format: epapp_<req_id>
    if len(parts) == 2:
        req_id = parts[1]
        req = ep_requests_col.find_one_and_update(
            {"req_id": req_id, "status": "pending"},
            {"$set": {"status": "approved", "processed_at": datetime.now().timestamp()}}
        )
        if not req:
            existing = ep_requests_col.find_one({"req_id": req_id})
            st = existing["status"] if existing else "not found"
            bot.send_message(ADMIN_ID, f"⚠️ Request already processed ({st}).")
            return
        u_id = req["user_id"]
        b_id = req["batch_id"]
    else:
        # Backward compatibility for old pending admin messages: epapp_<u_id>_<b_id>
        req = None
        u_id = int(parts[1])
        b_id = parts[2]

    b_data = batches_col.find_one({"batch_id": b_id})
    if not b_data:
        if req:
            ep_requests_col.update_one({"req_id": req["req_id"]}, {"$set": {"status": "failed"}})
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

        # Increment user's discounted batch counter for this active VIP cycle
        if req and req.get("is_discounted") and req.get("sub_id"):
            users_col.update_one(
                {"_id": req["sub_id"], "cycle_id": req.get("cycle_id")},
                {"$inc": {"discounted_batches_used": 1}}
            )

        bot.edit_message_text(
            f"✅ Approved & sent 3 episodes ({b_data['series_name']} - {b_data['batch_name']}) to user {u_id}.",
            call.message.chat.id,
            call.message.message_id
        )
    except Exception as e:
        if req:
            ep_requests_col.update_one({"req_id": req["req_id"]}, {"$set": {"status": "pending"}})
        bot.send_message(ADMIN_ID, f"❌ Error sending episodes: {e}")

@bot.callback_query_handler(func=lambda call: call.data.startswith('eprej_') and call.from_user.id == ADMIN_ID)
def cb_ep_reject(call):
    bot.answer_callback_query(call.id)
    parts = call.data.split('_')

    if len(parts) == 2:
        req_id = parts[1]
        req = ep_requests_col.find_one_and_update(
            {"req_id": req_id, "status": "pending"},
            {"$set": {"status": "rejected", "processed_at": datetime.now().timestamp()}}
        )
        if not req:
            bot.send_message(ADMIN_ID, "⚠️ Request already processed.")
            return
        u_id = req["user_id"]
    else:
        u_id = int(parts[1])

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
