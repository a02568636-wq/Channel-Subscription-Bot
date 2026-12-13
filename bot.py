import re
import os
import uuid
import html
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, LabeledPrice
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
ep_requests_col = db['ep_requests']
vip_requests_col = db['vip_requests']
user_states_col = db['user_states']
stars_payments_col = db['stars_payments']

admin_states = {}
state_lock = Lock()
stars_lock = Lock()

# --- PLAN TIER CONFIG (Single place to edit UPI + Telegram Stars pricing & limits) ---
NON_VIP_BATCH_PRICE = 59
NON_VIP_BATCH_STARS = 60

# Outside India (PK / BD / USA) Telegram Stars VIP Plans
# Format: (plan_mins, stars_amount, label, is_best_value)
STARS_VIP_PLANS = [
    (43200, 100, "30 Days", False),
    (129600, 250, "90 Days", False),
    (525600, 500, "365 Days", True),
]

def get_tier_config(plan_mins):
    m = int(plan_mins or 0)
    if m >= 525600:
        return {"plan_name": "365 Days VIP", "price": 6, "stars": 10, "per_ep": 2, "limit": None}   # Unlimited
    elif m >= 129600:
        return {"plan_name": "90 Days VIP", "price": 15, "stars": 20, "per_ep": 5, "limit": 15}
    elif m >= 43200:
        return {"plan_name": "30 Days VIP", "price": 27, "stars": 30, "per_ep": 9, "limit": 8}
    elif m >= 10080:
        return {"plan_name": "7 Days VIP", "price": 36, "stars": 40, "per_ep": 12, "limit": 3}
    return {"plan_name": "Non-VIP", "price": NON_VIP_BATCH_PRICE, "stars": NON_VIP_BATCH_STARS, "per_ep": None, "limit": 0}

def esc(text):
    return html.escape(str(text or ""))

def format_duration(mins):
    m = int(mins)
    if m < 60:
        return f"{m} Min"
    elif m < 1440:
        return f"{m // 60} Hours"
    return f"{m // 1440} Days"

def format_ep_count(count):
    n = int(count or 0)
    return f"{n} Episode" if n == 1 else f"{n} Episodes"

def format_quota_line(info):
    if not info["is_vip"]:
        return ""
    if info["limit"] is None:
        return "🎟 <b>Discounted Batches Left:</b> Unlimited ♾️\n"
    pending_note = f" ({info['pending']} pending)" if info["pending"] > 0 else ""
    return f"🎟 <b>Discounted Batches Left:</b> {info['remaining']}/{info['limit']}{pending_note}\n"

def update_admin_msg(call, new_text):
    try:
        if call.message.content_type in ('photo', 'document', 'video'):
            bot.edit_message_caption(new_text, call.message.chat.id, call.message.message_id)
        else:
            bot.edit_message_text(new_text, call.message.chat.id, call.message.message_id)
    except:
        try:
            bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
        except:
            pass
        bot.send_message(ADMIN_ID, new_text)

def send_admin_verification(text, markup, proof_type=None, proof_file_id=None):
    try:
        if proof_type == "photo" and proof_file_id:
            bot.send_photo(ADMIN_ID, proof_file_id, caption=text, reply_markup=markup, parse_mode="HTML")
            return
        elif proof_type == "document" and proof_file_id:
            bot.send_document(ADMIN_ID, proof_file_id, caption=text, reply_markup=markup, parse_mode="HTML")
            return
    except Exception:
        pass
    bot.send_message(ADMIN_ID, text, reply_markup=markup, parse_mode="HTML")

def set_user_pay_state(user_id, data):
    doc = dict(data)
    doc["user_id"] = int(user_id)
    doc["updated_at"] = datetime.now().timestamp()
    user_states_col.update_one({"user_id": int(user_id)}, {"$set": doc}, upsert=True)

def get_user_pay_state(user_id):
    return user_states_col.find_one({"user_id": int(user_id)})

def clear_user_pay_state(user_id):
    user_states_col.delete_one({"user_id": int(user_id)})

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
            "stars_price": NON_VIP_BATCH_STARS,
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
            "stars_price": cfg["stars"],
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
            "stars_price": cfg["stars"],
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
        "stars_price": NON_VIP_BATCH_STARS,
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

def grant_vip_access(u_id, ch_id, mins):
    u_id, ch_id, mins = int(u_id), int(ch_id), int(mins)
    label = format_duration(mins)
    cfg = get_tier_config(mins)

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
        quota_msg = f"🎟 <b>Extra Batch Benefit:</b> ₹{cfg['price']} / {cfg['stars']} ⭐ per batch (Unlimited ♾️)\n\n"
    elif cfg["limit"] > 0:
        quota_msg = f"🎟 <b>Extra Batch Benefit:</b> ₹{cfg['price']} / {cfg['stars']} ⭐ per batch (Max {cfg['limit']} Batches)\n\n"
    else:
        quota_msg = ""

    return link.invite_link, label, quota_msg

def save_current_admin_batch(chat_id):
    with state_lock:
        state = admin_states.get(ADMIN_ID)
        if not state or state.get("step") != "upload_videos":
            bot.send_message(chat_id, "⚠️ Koi active episode upload nahi chal raha (ya batch pehle hi save ho chuka hai).")
            return False

        files = state.get("files", [])
        if not files:
            bot.send_message(chat_id, "❌ Abhi tak koi video upload nahi hua hai. Pehle kam se kam 1 video bhejo.")
            return False

        files_sorted = sorted(files, key=lambda x: x["msg_id"])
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
        ep_count = len(clean_files)
        admin_states.pop(ADMIN_ID, None)

    bot.send_message(
        chat_id,
        f"🎉 <b>Episode Batch Saved!</b>\n\n"
        f"📺 Series: {esc(s_name)}\n"
        f"📦 Batch: {esc(b_name)}\n"
        f"🎬 Total Videos: <b>{format_ep_count(ep_count)}</b>\n\n"
        f"Ab audience bot me jakar ise buy kar sakti hai! Baad me hatane ke liye /manageep use karo.",
        parse_mode="HTML"
    )
    return True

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

    markup.add(InlineKeyboardButton("⭐ Outside India (PK / BD / USA — Pay with Stars)", callback_data=f"stars_menu_{ch_id}"))
    markup.add(InlineKeyboardButton("🎬 Buy Extra Episodes", callback_data="ep_menu"))
    markup.add(InlineKeyboardButton("📞 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}"))

    bot.send_message(
        chat_id,
        f"👑 <b>Welcome to {esc(ch_data['name'])}!</b>\n\n"
        f"🎬 <b>VIP Extra Episode Batch Benefits:</b>\n"
        f"• <b>7 Days VIP</b> — ₹36/batch (Max 3 Batches)\n"
        f"• <b>30 Days VIP</b> — ₹27/batch or 30 ⭐ (Max 8 Batches)\n"
        f"• <b>90 Days VIP</b> — ₹15/batch or 20 ⭐ (Max 15 Batches)\n"
        f"• <b>365 Days VIP</b> — ₹6/batch or 10 ⭐ (Unlimited ♾️)\n\n"
        f"👇 Select an <b>India UPI</b> plan below, or tap <b>Outside India (Stars)</b> for instant international payment:",
        reply_markup=markup,
        parse_mode="HTML"
    )

def send_stars_plans(chat_id, ch_id=None, edit_msg_id=None):
    if ch_id is not None:
        ch_data = channels_col.find_one({"channel_id": int(ch_id)})
    else:
        ch_data = channels_col.find_one({})

    if not ch_data:
        bot.send_message(chat_id, "❌ Channel not found.")
        return

    actual_ch_id = ch_data["channel_id"]
    markup = InlineKeyboardMarkup()
    for p_mins, stars_amt, label, is_best in STARS_VIP_PLANS:
        if is_best:
            btn_text = f"👑 {label} VIP — {stars_amt} ⭐ (Best Value)"
        else:
            btn_text = f"⭐ {label} VIP — {stars_amt} Stars"
        markup.add(InlineKeyboardButton(btn_text, callback_data=f"stars_vip_{actual_ch_id}_{p_mins}_{stars_amt}"))

    markup.add(InlineKeyboardButton("🎬 Buy Extra Episodes with ⭐ Stars", callback_data="ep_menu"))
    markup.add(InlineKeyboardButton("🇮🇳 Indian UPI Plans", callback_data=f"vip_menu_{actual_ch_id}"))
    markup.add(InlineKeyboardButton("📞 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}"))

    text = (
        f"🌍 <b>Outside India Payment — Telegram Stars ⭐</b>\n\n"
        f"Works directly inside Telegram in <b>Pakistan, Bangladesh, USA &amp; Worldwide</b> (no UPI or external site needed)!\n\n"
        f"⚡ <b>Instant Auto-Delivery:</b> Pay with Telegram Stars and receive your <b>{esc(ch_data['name'])}</b> invite link immediately!\n\n"
        f"⭐ <b>VIP Plans (Telegram Stars):</b>\n"
        f"• <b>30 Days VIP</b> — 100 ⭐ (Extra batches: 30 ⭐, Max 8)\n"
        f"• <b>90 Days VIP</b> — 250 ⭐ (Extra batches: 20 ⭐, Max 15)\n"
        f"• <b>365 Days VIP</b> — 500 ⭐ (Extra batches: 10 ⭐, Unlimited ♾️)\n\n"
        f"👇 Tap a plan below to pay instantly with Stars:"
    )

    if edit_msg_id:
        bot.edit_message_text(text, chat_id, edit_msg_id, reply_markup=markup, parse_mode="HTML")
    else:
        bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")

def submit_vip_proof(user, chat_id, state, proof_type, proof_file_id, proof_text):
    ch_id = int(state["ch_id"])
    mins = int(state["mins"])
    ch_data = channels_col.find_one({"channel_id": ch_id})
    if not ch_data:
        clear_user_pay_state(user.id)
        bot.send_message(chat_id, "❌ Channel not found. Please start again using /start.")
        return

    price = ch_data['plans'].get(str(mins), state.get("price", ""))
    label = format_duration(mins)
    uname = f"@{user.username}" if user.username else "No Username"
    now = datetime.now().timestamp()
    safe_proof_text = (proof_text or "").strip()[:300]

    # If user already has a pending VIP request for same plan, update its proof & resend to Admin
    existing = vip_requests_col.find_one({
        "user_id": user.id,
        "channel_id": ch_id,
        "mins": mins,
        "status": "pending"
    })
    if existing:
        req_id = existing["req_id"]
        vip_requests_col.update_one(
            {"req_id": req_id},
            {"$set": {
                "proof_type": proof_type,
                "proof_file_id": proof_file_id,
                "proof_text": safe_proof_text,
                "updated_at": now
            }}
        )
    else:
        req_id = uuid.uuid4().hex[:10]
        vip_requests_col.insert_one({
            "req_id": req_id,
            "user_id": user.id,
            "user_name": user.first_name,
            "username": uname,
            "channel_id": ch_id,
            "channel_name": ch_data["name"],
            "mins": mins,
            "label": label,
            "price": price,
            "proof_type": proof_type,
            "proof_file_id": proof_file_id,
            "proof_text": safe_proof_text,
            "status": "pending",
            "created_at": now
        })

    clear_user_pay_state(user.id)

    proof_note = f"🧾 <b>UTR / Note:</b> {esc(safe_proof_text)}\n" if safe_proof_text else ""
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("✅ Approve VIP", callback_data=f"vapp_{req_id}"))
    markup.add(InlineKeyboardButton("❌ Reject", callback_data=f"vrej_{req_id}"))

    admin_text = (
        f"🔔 <b>VIP Payment Verification!</b>\n\n"
        f"👤 User: {esc(user.first_name)} ({esc(uname)})\n"
        f"🆔 User ID: <code>{user.id}</code>\n"
        f"📢 Channel: {esc(ch_data['name'])}\n"
        f"📦 Plan: <b>{esc(label)} VIP</b>\n"
        f"💰 Price: <b>₹{esc(price)}</b>\n"
        f"{proof_note}\n"
        f"Verify karke Approve ya Reject dabao:"
    )
    send_admin_verification(admin_text, markup, proof_type=proof_type, proof_file_id=proof_file_id)

    bot.send_message(
        chat_id,
        f"✅ <b>Payment Proof Received!</b>\n\n"
        f"📦 <b>Plan:</b> {esc(label)} VIP (₹{esc(price)})\n"
        f"⏳ Admin aapka payment check karke <b>yahin bot me</b> aapka VIP channel invite link bhej denge (usually within a few minutes to 12 hours).\n\n"
        f"⚠️ <i>Dobara payment mat karna — aapka request safely submit ho gaya hai!</i>",
        parse_mode="HTML"
    )

def submit_ep_proof(user, chat_id, state, proof_type, proof_file_id, proof_text):
    b_id = state["batch_id"]
    quoted_price = state.get("quoted_price")
    b_data = batches_col.find_one({"batch_id": b_id})
    if not b_data:
        clear_user_pay_state(user.id)
        bot.send_message(chat_id, "❌ This episode batch is no longer available.")
        return

    now = datetime.now().timestamp()
    uname = f"@{user.username}" if user.username else "No Username"
    safe_proof_text = (proof_text or "").strip()[:300]
    ep_count = len(b_data.get("files", []))
    ep_label = format_ep_count(ep_count)

    existing_pending = ep_requests_col.find_one({
        "user_id": user.id,
        "batch_id": b_id,
        "status": "pending"
    })
    if existing_pending:
        req_id = existing_pending["req_id"]
        ep_requests_col.update_one(
            {"req_id": req_id},
            {"$set": {
                "proof_type": proof_type,
                "proof_file_id": proof_file_id,
                "proof_text": safe_proof_text,
                "updated_at": now
            }}
        )
        clear_user_pay_state(user.id)

        proof_note = f"🧾 <b>UTR / Note:</b> {esc(safe_proof_text)}\n" if safe_proof_text else ""
        markup = InlineKeyboardMarkup()
        markup.add(InlineKeyboardButton(f"✅ Approve & Send {ep_label}", callback_data=f"epapp_{req_id}"))
        markup.add(InlineKeyboardButton("❌ Reject", callback_data=f"eprej_{req_id}"))

        admin_text = (
            f"🎬 <b>Updated Proof — Episode Payment Verification!</b>\n\n"
            f"👤 User: {esc(user.first_name)} ({esc(uname)})\n"
            f"🆔 User ID: <code>{user.id}</code>\n"
            f"📺 Series: {esc(b_data['series_name'])}\n"
            f"📦 Batch: {esc(b_data['batch_name'])} ({ep_label})\n"
            f"🏷 Tier: {esc(existing_pending.get('tier_label'))}\n"
            f"💰 Price: <b>₹{existing_pending.get('price')}</b>\n"
            f"{proof_note}\n"
            f"Verify karke Approve ya Reject dabao:"
        )
        send_admin_verification(admin_text, markup, proof_type=proof_type, proof_file_id=proof_file_id)

        bot.send_message(
            chat_id,
            f"✅ <b>Payment Proof Updated &amp; Sent!</b>\n\n"
            f"📺 <b>Series:</b> {esc(b_data['series_name'])}\n"
            f"📦 <b>Batch:</b> {esc(b_data['batch_name'])} ({ep_label})\n"
            f"⏳ Admin verify karte hi aapke episodes <b>yahin bot me</b> bhej diye jayenge.",
            parse_mode="HTML"
        )
        return

    info = get_user_batch_info(user.id)
    if quoted_price is not None and int(quoted_price) != int(info["price"]):
        clear_user_pay_state(user.id)
        warn_markup = InlineKeyboardMarkup()
        if info["channel_id"]:
            warn_markup.add(InlineKeyboardButton("⬆️ Upgrade VIP Plan", callback_data=f"vip_menu_{info['channel_id']}"))
        warn_markup.add(InlineKeyboardButton("🎬 Back to Extra Episodes", callback_data="ep_menu"))
        bot.send_message(
            chat_id,
            f"⚠️ <b>Price Updated!</b>\n\n"
            f"Your discounted batch quota is now full (or your VIP status changed). "
            f"Current price for this batch is <b>₹{info['price']}</b>.\n\n"
            f"Please select the batch again to check the updated price.",
            reply_markup=warn_markup,
            parse_mode="HTML"
        )
        return

    req_id = uuid.uuid4().hex[:10]
    ep_requests_col.insert_one({
        "req_id": req_id,
        "user_id": user.id,
        "user_name": user.first_name,
        "username": uname,
        "batch_id": b_id,
        "series_name": b_data['series_name'],
        "batch_name": b_data['batch_name'],
        "price": info["price"],
        "tier_label": info["tier_label"],
        "is_discounted": info["is_discounted"],
        "sub_id": info["sub_id"],
        "cycle_id": info["cycle_id"],
        "payment_method": "upi",
        "proof_type": proof_type,
        "proof_file_id": proof_file_id,
        "proof_text": safe_proof_text,
        "status": "pending",
        "created_at": now
    })
    clear_user_pay_state(user.id)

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

    proof_note = f"🧾 <b>UTR / Note:</b> {esc(safe_proof_text)}\n" if safe_proof_text else ""
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton(f"✅ Approve & Send {ep_label}", callback_data=f"epapp_{req_id}"))
    markup.add(InlineKeyboardButton("❌ Reject", callback_data=f"eprej_{req_id}"))

    admin_text = (
        f"🎬 <b>Episode Batch Payment Verification!</b>\n\n"
        f"👤 User: {esc(user.first_name)} ({esc(uname)})\n"
        f"🆔 User ID: <code>{user.id}</code>\n"
        f"📺 Series: {esc(b_data['series_name'])}\n"
        f"📦 Batch: {esc(b_data['batch_name'])} ({ep_label})\n"
        f"🏷 Tier: {esc(info['tier_label'])}\n"
        f"{admin_quota_line}"
        f"💰 Price: <b>₹{info['price']}</b>\n"
        f"{proof_note}\n"
        f"Verify karke Approve ya Reject dabao:"
    )
    send_admin_verification(admin_text, markup, proof_type=proof_type, proof_file_id=proof_file_id)

    bot.send_message(
        chat_id,
        f"✅ <b>Payment Proof Received!</b>\n\n"
        f"📺 <b>Series:</b> {esc(b_data['series_name'])}\n"
        f"📦 <b>Batch:</b> {esc(b_data['batch_name'])} ({ep_label})\n"
        f"⏳ Admin verify karte hi aapke {ep_label.lower()} <b>yahin bot me</b> bhej diye jayenge (usually within a few minutes to 12 hours).\n\n"
        f"⚠️ <i>Dobara payment mat karna — aapka request safely submit ho gaya hai!</i>",
        parse_mode="HTML"
    )

# --- START, COMPLIANCE & ADMIN COMMANDS ---

@bot.message_handler(commands=['start'])
def start_handler(message):
    user_id = message.from_user.id
    text = message.text.split()

    if user_id != ADMIN_ID:
        clear_user_pay_state(user_id)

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
            "<b>Pending Payments &amp; Manual Actions:</b>\n"
            "/pending - View ALL Pending VIP &amp; Episode Requests\n"
            "/givevip &lt;user_id&gt; &lt;days&gt; - Manually Send VIP Link\n"
            "/msg &lt;user_id&gt; &lt;text&gt; - Message Any User via Bot\n\n"
            "<b>VIP Channel:</b>\n"
            "/add - Add/Edit Channel &amp; Prices\n"
            "/channels - Manage Existing Channels\n\n"
            "<b>Extra &amp; Bonus Episodes:</b>\n"
            "/addep - Upload Episode Batch (1, 3, 3+1 Bonus, etc.)\n"
            "/done - Save Current Episode Batch\n"
            "/manageep - View/Delete Series &amp; Batches\n"
            "/cancel - Cancel Current Upload\n\n"
            "<b>Telegram Stars Management:</b>\n"
            "/starslog - View Stars Earnings &amp; Recent Payments\n"
            "/refund &lt;user_id&gt; &lt;charge_id&gt; - Refund a Stars Payment",
            parse_mode="HTML"
        )
    else:
        markup = InlineKeyboardMarkup()
        first_ch = channels_col.find_one({})
        if first_ch:
            markup.add(InlineKeyboardButton(f"👑 Join {first_ch['name']} (India UPI)", callback_data=f"vip_menu_{first_ch['channel_id']}"))
            markup.add(InlineKeyboardButton("⭐ Outside India (PK / BD / USA — Stars)", callback_data=f"stars_menu_{first_ch['channel_id']}"))
        markup.add(InlineKeyboardButton("🎬 Buy Extra Episodes", callback_data="ep_menu"))
        markup.add(InlineKeyboardButton("📞 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}"))

        bot.send_message(
            message.chat.id,
            "🔥 <b>Welcome to Mistic Senpai VIP!</b>\n\nChoose an option below:",
            reply_markup=markup,
            parse_mode="HTML"
        )

@bot.message_handler(commands=['paysupport', 'support'])
def paysupport_handler(message):
    markup = InlineKeyboardMarkup().add(
        InlineKeyboardButton("📞 Contact Admin Support", url=f"https://t.me/{CONTACT_USERNAME}")
    )
    bot.send_message(
        message.chat.id,
        "🛟 <b>Payment Support</b>\n\n"
        "If you faced any issue with a <b>Telegram Stars</b> or <b>UPI</b> payment (such as missing link or episodes), "
        "please tap the button below and share your <b>User ID</b> (<code>" + str(message.from_user.id) + "</code>) with Admin.\n\n"
        "💡 <i>Tip: For UPI payments, you can send your payment screenshot or 12-digit UTR number directly inside this bot after selecting your plan — no DM needed!</i>",
        reply_markup=markup,
        parse_mode="HTML"
    )

@bot.message_handler(commands=['terms'])
def terms_handler(message):
    markup = InlineKeyboardMarkup().add(
        InlineKeyboardButton("📞 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}")
    )
    bot.send_message(
        message.chat.id,
        "📜 <b>Terms of Service</b>\n\n"
        "• VIP subscriptions grant time-limited access to our private Telegram channel.\n"
        "• Extra &amp; Bonus Episode Batches are digital content delivered directly inside this bot.\n"
        "• Telegram Stars payments are delivered automatically right after payment confirmation.\n"
        "• If a technical error prevents delivery, contact Admin via /paysupport for resolution or Stars refund.",
        reply_markup=markup,
        parse_mode="HTML"
    )

@bot.message_handler(commands=['givevip'], func=lambda m: m.from_user.id == ADMIN_ID)
def admin_give_vip(message):
    parts = message.text.split()
    if len(parts) != 3:
        bot.send_message(
            ADMIN_ID,
            "Usage: <code>/givevip USER_ID DAYS</code>\nExample: <code>/givevip 7987431750 7</code> (for 7 Days VIP)",
            parse_mode="HTML"
        )
        return
    try:
        u_id = int(parts[1])
        days = int(parts[2])
        if days <= 0:
            raise ValueError
    except ValueError:
        bot.send_message(ADMIN_ID, "❌ User ID aur Days valid numbers hone chahiye.")
        return

    first_ch = channels_col.find_one({})
    if not first_ch:
        bot.send_message(ADMIN_ID, "❌ Koi channel configured nahi hai. Pehle /add karo.")
        return

    mins = days * 1440
    try:
        invite_link, label, quota_msg = grant_vip_access(u_id, first_ch["channel_id"], mins)
        bot.send_message(
            u_id,
            f"🥳 <b>VIP Access Activated!</b>\n\n"
            f"📦 <b>Subscription:</b> {esc(label)} VIP\n"
            f"{quota_msg}"
            f"🔗 <b>Join Link:</b> {invite_link}\n\n"
            f"⚠️ Note: This link is for one-time use and your access will expire in {esc(label)}.",
            parse_mode="HTML"
        )
        bot.send_message(ADMIN_ID, f"✅ Manually sent {label} VIP link to user <code>{u_id}</code>.", parse_mode="HTML")
    except Exception as e:
        bot.send_message(ADMIN_ID, f"❌ Error (user ne shayad bot start nahi kiya hai): {e}")

@bot.message_handler(commands=['msg'], func=lambda m: m.from_user.id == ADMIN_ID)
def admin_msg_user(message):
    parts = message.text.split(maxsplit=2)
    if len(parts) < 3:
        bot.send_message(
            ADMIN_ID,
            "Usage: <code>/msg USER_ID MESSAGE</code>\nExample: <code>/msg 7987431750 Aapka screenshot clear nahi hai, dubara bhejiye.</code>",
            parse_mode="HTML"
        )
        return
    try:
        u_id = int(parts[1])
    except ValueError:
        bot.send_message(ADMIN_ID, "❌ Invalid User ID.")
        return
    text_to_send = parts[2].strip()
    try:
        bot.send_message(u_id, f"📩 <b>Message from Admin:</b>\n\n{esc(text_to_send)}", parse_mode="HTML")
        bot.send_message(ADMIN_ID, f"✅ Message sent to user <code>{u_id}</code>.", parse_mode="HTML")
    except Exception as e:
        bot.send_message(ADMIN_ID, f"❌ Failed to send message: {e}")

@bot.message_handler(commands=['pending'], func=lambda m: m.from_user.id == ADMIN_ID)
def admin_list_pending(message):
    pending_vip = list(vip_requests_col.find({"status": "pending"}).sort("created_at", 1))
    pending_ep = list(ep_requests_col.find({"status": "pending"}).sort("created_at", 1))

    if not pending_vip and not pending_ep:
        bot.send_message(ADMIN_ID, "✅ Abhi koi pending VIP ya Episode payment request nahi hai!")
        return

    bot.send_message(
        ADMIN_ID,
        f"⏳ <b>Pending Requests Summary</b>\n"
        f"• Pending VIP Requests: <b>{len(pending_vip)}</b>\n"
        f"• Pending Episode Requests: <b>{len(pending_ep)}</b>\n\n"
        f"Sabhi pending requests neeche fresh Approve / Reject buttons ke saath bhej raha hoon:",
        parse_mode="HTML"
    )

    for req in pending_vip:
        req_id = req.get("req_id")
        if not req_id:
            continue
        dt = datetime.fromtimestamp(req.get("created_at", 0)).strftime("%d-%b %I:%M %p") if req.get("created_at") else "N/A"
        user_display = req.get("user_name") or "User"
        uname_str = f" ({req['username']})" if req.get("username") else ""
        proof_note = f"🧾 <b>UTR / Note:</b> {esc(req.get('proof_text'))}\n" if req.get("proof_text") else ""

        markup = InlineKeyboardMarkup()
        markup.add(InlineKeyboardButton("✅ Approve VIP", callback_data=f"vapp_{req_id}"))
        markup.add(InlineKeyboardButton("❌ Reject", callback_data=f"vrej_{req_id}"))

        text = (
            f"⏳ <b>Pending VIP Request</b>\n\n"
            f"👤 User: {esc(user_display)}{esc(uname_str)}\n"
            f"🆔 User ID: <code>{req.get('user_id')}</code>\n"
            f"📢 Channel: {esc(req.get('channel_name'))}\n"
            f"📦 Plan: <b>{esc(req.get('label'))} VIP</b>\n"
            f"💰 Price: <b>₹{esc(req.get('price'))}</b>\n"
            f"{proof_note}"
            f"🕒 Time: {dt}"
        )
        send_admin_verification(text, markup, proof_type=req.get("proof_type"), proof_file_id=req.get("proof_file_id"))

    for req in pending_ep:
        req_id = req.get("req_id")
        if not req_id:
            continue
        b_data = batches_col.find_one({"batch_id": req.get("batch_id")})
        ep_label = format_ep_count(len(b_data.get("files", []))) if b_data else "⚠️ Batch Removed"
        dt = datetime.fromtimestamp(req.get("created_at", 0)).strftime("%d-%b %I:%M %p") if req.get("created_at") else "N/A"
        user_display = req.get("user_name") or "User"
        uname_str = f" ({req['username']})" if req.get("username") else ""
        proof_note = f"🧾 <b>UTR / Note:</b> {esc(req.get('proof_text'))}\n" if req.get("proof_text") else ""

        markup = InlineKeyboardMarkup()
        markup.add(InlineKeyboardButton(f"✅ Approve & Send {ep_label}", callback_data=f"epapp_{req_id}"))
        markup.add(InlineKeyboardButton("❌ Reject", callback_data=f"eprej_{req_id}"))

        text = (
            f"⏳ <b>Pending Episode Request</b>\n\n"
            f"👤 User: {esc(user_display)}{esc(uname_str)}\n"
            f"🆔 User ID: <code>{req.get('user_id')}</code>\n"
            f"📺 Series: {esc(req.get('series_name'))}\n"
            f"📦 Batch: {esc(req.get('batch_name'))} ({ep_label})\n"
            f"🏷 Tier: {esc(req.get('tier_label'))}\n"
            f"💰 Price: <b>₹{req.get('price')}</b>\n"
            f"{proof_note}"
            f"🕒 Time: {dt}"
        )
        send_admin_verification(text, markup, proof_type=req.get("proof_type"), proof_file_id=req.get("proof_file_id"))

@bot.message_handler(commands=['starslog'], func=lambda m: m.from_user.id == ADMIN_ID)
def admin_stars_log(message):
    all_paid = list(stars_payments_col.find({"status": "delivered"}).sort("created_at", -1))
    total_stars = sum(int(p.get("stars", 0)) for p in all_paid)
    recent = all_paid[:10]

    if not recent:
        bot.send_message(ADMIN_ID, "⭐ Abhi tak koi Telegram Stars payment receive nahi hui hai.")
        return

    lines = [
        f"⭐ <b>Telegram Stars Earnings Summary</b>\n",
        f"Total Delivered Orders: <b>{len(all_paid)}</b>",
        f"Total Stars Earned: <b>{total_stars} ⭐</b> (~₹{int(total_stars * 1.1)})\n",
        f"<b>Last {len(recent)} Payments:</b>"
    ]
    for p in recent:
        dt = datetime.fromtimestamp(p.get("created_at", 0)).strftime("%d-%b %I:%M %p")
        lines.append(
            f"• {dt} | User <code>{p['user_id']}</code> | <b>{p['stars']} ⭐</b> | {esc(p.get('item_label', p.get('kind', '')))} | ID: <code>{esc(p['charge_id'])}</code>"
        )

    bot.send_message(ADMIN_ID, "\n".join(lines), parse_mode="HTML")

@bot.message_handler(commands=['refund'], func=lambda m: m.from_user.id == ADMIN_ID)
def admin_refund_stars(message):
    parts = message.text.split()
    if len(parts) != 3:
        bot.send_message(
            ADMIN_ID,
            "Usage: <code>/refund USER_ID CHARGE_ID</code>\n(Charge ID tumhe payment alert ya /starslog me mil jayega)",
            parse_mode="HTML"
        )
        return
    try:
        u_id = int(parts[1])
        charge_id = parts[2].strip()
    except ValueError:
        bot.send_message(ADMIN_ID, "❌ Invalid User ID.")
        return

    try:
        ok = bot.refund_star_payment(u_id, charge_id)
        if ok:
            stars_payments_col.update_one(
                {"charge_id": charge_id},
                {"$set": {"status": "refunded", "refunded_at": datetime.now().timestamp()}}
            )
            bot.send_message(ADMIN_ID, f"✅ Refunded Telegram Stars payment <code>{esc(charge_id)}</code> to user <code>{u_id}</code>.", parse_mode="HTML")
            try:
                bot.send_message(u_id, "⭐ Your Telegram Stars payment has been refunded by Admin.")
            except:
                pass
        else:
            bot.send_message(ADMIN_ID, "❌ Refund failed (Telegram returned False).")
    except Exception as e:
        bot.send_message(ADMIN_ID, f"❌ Refund error: {e}")

@bot.message_handler(commands=['done'], func=lambda m: m.from_user.id == ADMIN_ID)
def done_upload_cmd(message):
    save_current_admin_batch(ADMIN_ID)

@bot.message_handler(commands=['cancel'], func=lambda m: m.from_user.id == ADMIN_ID)
def cancel_action(message):
    with state_lock:
        admin_states.pop(ADMIN_ID, None)
    bot.send_message(ADMIN_ID, "❌ Current action cancelled.")

@bot.callback_query_handler(func=lambda call: call.data == "cancel_pay")
def cb_cancel_pay(call):
    bot.answer_callback_query(call.id)
    clear_user_pay_state(call.from_user.id)
    bot.send_message(call.message.chat.id, "❌ Payment proof submission cancelled. Tap /start to view plans anytime.")

@bot.callback_query_handler(func=lambda call: call.data.startswith('vip_menu_'))
def cb_vip_menu(call):
    bot.answer_callback_query(call.id)
    ch_id = int(call.data.split('_')[2])
    send_vip_plans(call.message.chat.id, ch_id)

# --- TELEGRAM STARS (XTR) INVOICE & AUTO-DELIVERY FLOW ---

@bot.callback_query_handler(func=lambda call: call.data.startswith('stars_menu_'))
def cb_stars_menu(call):
    bot.answer_callback_query(call.id)
    ch_id = int(call.data.split('_')[2])
    send_stars_plans(call.message.chat.id, ch_id)

@bot.callback_query_handler(func=lambda call: call.data.startswith('stars_vip_'))
def cb_stars_vip_invoice(call):
    bot.answer_callback_query(call.id)
    _, _, ch_id, mins, stars_amt = call.data.split('_')
    ch_id, mins, stars_amt = int(ch_id), int(mins), int(stars_amt)

    valid = any(p[0] == mins and p[1] == stars_amt for p in STARS_VIP_PLANS)
    ch_data = channels_col.find_one({"channel_id": ch_id})
    if not valid or not ch_data:
        bot.send_message(call.message.chat.id, "❌ Plan not available. Please open the menu again.")
        return

    label = format_duration(mins)
    cfg = get_tier_config(mins)
    if cfg["limit"] is None:
        perk_desc = f"Includes {cfg['stars']} Stars/batch (Unlimited discounted batches)."
    else:
        perk_desc = f"Includes {cfg['stars']} Stars/batch (up to {cfg['limit']} discounted batches)."

    payload = f"svip|{ch_id}|{mins}|{stars_amt}"
    try:
        bot.send_invoice(
            chat_id=call.message.chat.id,
            title=f"{label} VIP — {ch_data['name']}",
            description=f"Instant one-time invite link to {ch_data['name']} for {label}. {perk_desc}",
            invoice_payload=payload,
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=f"{label} VIP Access", amount=stars_amt)]
        )
    except Exception as e:
        bot.send_message(call.message.chat.id, "❌ Unable to create Stars invoice right now. Please try again or contact Admin.")
        bot.send_message(ADMIN_ID, f"❌ Stars VIP invoice error for user {call.from_user.id}: {e}")

@bot.callback_query_handler(func=lambda call: call.data.startswith('stars_ep_'))
def cb_stars_ep_invoice(call):
    bot.answer_callback_query(call.id)
    b_id = call.data.split('_')[2]
    b_data = batches_col.find_one({"batch_id": b_id})
    if not b_data:
        bot.send_message(call.message.chat.id, "❌ This episode batch is no longer available.")
        return

    info = get_user_batch_info(call.from_user.id)
    stars_price = int(info["stars_price"])
    ep_count = len(b_data.get("files", []))
    ep_label = format_ep_count(ep_count)
    disc_flag = "1" if info["is_discounted"] else "0"
    payload = f"sep|{b_id}|{stars_price}|{disc_flag}"

    try:
        bot.send_invoice(
            chat_id=call.message.chat.id,
            title=f"{b_data['series_name']} — {b_data['batch_name']}",
            description=f"Instant delivery of {ep_label} ({info['tier_label']}).",
            invoice_payload=payload,
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=f"{ep_label} Batch", amount=stars_price)]
        )
    except Exception as e:
        bot.send_message(call.message.chat.id, "❌ Unable to create Stars invoice right now. Please try again or contact Admin.")
        bot.send_message(ADMIN_ID, f"❌ Stars Episode invoice error for user {call.from_user.id}: {e}")

@bot.pre_checkout_query_handler(func=lambda query: True)
def handle_pre_checkout(query):
    try:
        if query.currency != "XTR":
            bot.answer_pre_checkout_query(query.id, ok=False, error_message="Only Telegram Stars (XTR) payments are accepted here.")
            return

        parts = (query.invoice_payload or "").split("|")
        kind = parts[0] if parts else ""

        if kind == "svip" and len(parts) == 4:
            ch_id, mins, expected_stars = int(parts[1]), int(parts[2]), int(parts[3])
            valid = any(p[0] == mins and p[1] == expected_stars for p in STARS_VIP_PLANS)
            ch_data = channels_col.find_one({"channel_id": ch_id})
            if not valid or not ch_data or query.total_amount != expected_stars:
                bot.answer_pre_checkout_query(query.id, ok=False, error_message="This VIP plan is outdated. Please reopen the VIP menu.")
                return
            bot.answer_pre_checkout_query(query.id, ok=True)
            return

        elif kind == "sep" and len(parts) == 4:
            b_id, expected_stars = parts[1], int(parts[2])
            b_data = batches_col.find_one({"batch_id": b_id})
            if not b_data:
                bot.answer_pre_checkout_query(query.id, ok=False, error_message="Sorry, this episode batch is no longer available.")
                return
            info = get_user_batch_info(query.from_user.id)
            if query.total_amount != int(info["stars_price"]) or expected_stars != int(info["stars_price"]):
                bot.answer_pre_checkout_query(
                    query.id,
                    ok=False,
                    error_message=f"Price updated to {info['stars_price']} Stars (your discounted limit or VIP status changed). Please select the batch again."
                )
                return
            bot.answer_pre_checkout_query(query.id, ok=True)
            return

        bot.answer_pre_checkout_query(query.id, ok=False, error_message="Invalid payment payload. Please try again from the menu.")
    except Exception as e:
        try:
            bot.answer_pre_checkout_query(query.id, ok=False, error_message="Temporary error verifying order. Please try again.")
        except:
            pass
        bot.send_message(ADMIN_ID, f"⚠️ Pre-checkout error: {e}")

@bot.message_handler(content_types=['successful_payment'])
def handle_successful_payment(message):
    sp = message.successful_payment
    if not sp or sp.currency != "XTR":
        return

    user = message.from_user
    u_id = user.id
    uname = f"@{user.username}" if user.username else "No Username"
    charge_id = sp.telegram_payment_charge_id
    stars_paid = int(sp.total_amount)
    payload = sp.invoice_payload or ""
    parts = payload.split("|")
    kind = parts[0] if parts else ""
    now = datetime.now().timestamp()

    with stars_lock:
        if stars_payments_col.find_one({"charge_id": charge_id}):
            return
        stars_payments_col.insert_one({
            "charge_id": charge_id,
            "user_id": u_id,
            "username": uname,
            "kind": kind,
            "payload": payload,
            "stars": stars_paid,
            "currency": sp.currency,
            "status": "processing",
            "created_at": now
        })

    # --- DELIVER VIP PLAN ---
    if kind == "svip" and len(parts) == 4:
        ch_id, mins = int(parts[1]), int(parts[2])
        ch_data = channels_col.find_one({"channel_id": ch_id})
        ch_name = ch_data["name"] if ch_data else str(ch_id)

        try:
            invite_link, label, quota_msg = grant_vip_access(u_id, ch_id, mins)
            stars_payments_col.update_one(
                {"charge_id": charge_id},
                {"$set": {"status": "delivered", "item_label": f"{label} VIP ({ch_name})", "delivered_at": datetime.now().timestamp()}}
            )
            bot.send_message(
                u_id,
                f"🥳 <b>Telegram Stars Payment Confirmed!</b>\n\n"
                f"⭐ <b>Paid:</b> {stars_paid} Stars\n"
                f"📦 <b>Subscription:</b> {esc(label)} VIP\n"
                f"{quota_msg}"
                f"🔗 <b>Join Link:</b> {invite_link}\n\n"
                f"⚠️ Note: This link is for one-time use and your access will expire in {esc(label)}. "
                f"(If you are already in the channel, your upgraded plan &amp; batch quota are now active!)",
                parse_mode="HTML"
            )
            bot.send_message(
                ADMIN_ID,
                f"⭐ <b>Auto VIP Delivered (Telegram Stars)!</b>\n\n"
                f"👤 User: {esc(user.first_name)} ({esc(uname)})\n"
                f"🆔 User ID: <code>{u_id}</code>\n"
                f"📢 Channel: {esc(ch_name)}\n"
                f"📦 Plan: {esc(label)} VIP\n"
                f"⭐ Received: <b>{stars_paid} Stars</b>\n"
                f"🧾 Charge ID: <code>{esc(charge_id)}</code>",
                parse_mode="HTML"
            )
        except Exception as e:
            stars_payments_col.update_one({"charge_id": charge_id}, {"$set": {"status": "delivery_error", "error": str(e)}})
            u_markup = InlineKeyboardMarkup().add(
                InlineKeyboardButton("📞 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}")
            )
            bot.send_message(
                u_id,
                "⚠️ Your Stars payment was received, but generating the invite link hit a temporary error. "
                "Admin has been notified and will send your link shortly (or refund your Stars).",
                reply_markup=u_markup
            )
            bot.send_message(
                ADMIN_ID,
                f"🚨 <b>Stars VIP Delivery Failed!</b>\n\n"
                f"User: <code>{u_id}</code> | Paid: {stars_paid} ⭐\n"
                f"Error: {esc(e)}\n"
                f"Refund cmd if needed: <code>/refund {u_id} {esc(charge_id)}</code>",
                parse_mode="HTML"
            )
        return

    # --- DELIVER EPISODE BATCH ---
    if kind == "sep" and len(parts) == 4:
        b_id = parts[1]
        b_data = batches_col.find_one({"batch_id": b_id})
        if not b_data:
            stars_payments_col.update_one({"charge_id": charge_id}, {"$set": {"status": "batch_missing"}})
            bot.send_message(u_id, "⚠️ This batch was just removed. Admin has been notified to refund your Stars.")
            bot.send_message(
                ADMIN_ID,
                f"🚨 <b>Stars Batch Missing!</b> User <code>{u_id}</code> paid {stars_paid} ⭐ for deleted batch {esc(b_id)}.\n"
                f"Refund cmd: <code>/refund {u_id} {esc(charge_id)}</code>",
                parse_mode="HTML"
            )
            return

        info = get_user_batch_info(u_id)
        files = b_data.get("files", [])
        ep_count = len(files)
        ep_label = format_ep_count(ep_count)
        try:
            bot.send_message(
                u_id,
                f"🥳 <b>Telegram Stars Payment Confirmed!</b>\n\n"
                f"⭐ <b>Paid:</b> {stars_paid} Stars\n"
                f"📺 <b>Series:</b> {esc(b_data['series_name'])}\n"
                f"📦 <b>Batch:</b> {esc(b_data['batch_name'])} ({ep_label})\n\n"
                f"🎬 Sending your {ep_label.lower()} below...",
                parse_mode="HTML"
            )

            for idx, f in enumerate(files, start=1):
                cap = f.get('caption') or f"{b_data['series_name']} | {b_data['batch_name']} (File {idx}/{ep_count})"
                if f['type'] == 'video':
                    bot.send_video(u_id, f['file_id'], caption=cap, protect_content=True)
                else:
                    bot.send_document(u_id, f['file_id'], caption=cap, protect_content=True)

            if info["is_discounted"] and info["sub_id"]:
                users_col.update_one(
                    {"_id": info["sub_id"], "cycle_id": info["cycle_id"]},
                    {"$inc": {"discounted_batches_used": 1}}
                )

            ep_requests_col.insert_one({
                "req_id": uuid.uuid4().hex[:10],
                "user_id": u_id,
                "user_name": user.first_name,
                "username": uname,
                "batch_id": b_id,
                "series_name": b_data['series_name'],
                "batch_name": b_data['batch_name'],
                "price": info["price"],
                "stars_paid": stars_paid,
                "tier_label": info["tier_label"],
                "is_discounted": info["is_discounted"],
                "sub_id": info["sub_id"],
                "cycle_id": info["cycle_id"],
                "payment_method": "stars",
                "charge_id": charge_id,
                "status": "approved",
                "created_at": now,
                "processed_at": datetime.now().timestamp()
            })

            stars_payments_col.update_one(
                {"charge_id": charge_id},
                {"$set": {
                    "status": "delivered",
                    "item_label": f"{b_data['series_name']} - {b_data['batch_name']} ({ep_label})",
                    "delivered_at": datetime.now().timestamp()
                }}
            )

            bot.send_message(
                ADMIN_ID,
                f"⭐ <b>Auto Episode Batch Delivered (Stars)!</b>\n\n"
                f"👤 User: {esc(user.first_name)} ({esc(uname)})\n"
                f"🆔 User ID: <code>{u_id}</code>\n"
                f"📺 Series: {esc(b_data['series_name'])}\n"
                f"📦 Batch: {esc(b_data['batch_name'])} ({ep_label})\n"
                f"⭐ Received: <b>{stars_paid} Stars</b>\n"
                f"🧾 Charge ID: <code>{esc(charge_id)}</code>",
                parse_mode="HTML"
            )
        except Exception as e:
            stars_payments_col.update_one({"charge_id": charge_id}, {"$set": {"status": "delivery_error", "error": str(e)}})
            u_markup = InlineKeyboardMarkup().add(
                InlineKeyboardButton("📞 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}")
            )
            bot.send_message(
                u_id,
                "⚠️ Your Stars payment was received, but sending the episodes hit a temporary error. "
                "Admin has been notified and will send your episodes or refund your Stars.",
                reply_markup=u_markup
            )
            bot.send_message(
                ADMIN_ID,
                f"🚨 <b>Stars Episode Delivery Failed!</b>\n\n"
                f"User: <code>{u_id}</code> | Paid: {stars_paid} ⭐ | Batch: {esc(b_data['series_name'])} - {esc(b_data['batch_name'])}\n"
                f"Error: {esc(e)}\n"
                f"Refund cmd if needed: <code>/refund {u_id} {esc(charge_id)}</code>",
                parse_mode="HTML"
            )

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

# --- USER: VIP PAYMENT FLOW (INDIA UPI — DIRECT IN-BOT SCREENSHOT / UTR) ---

@bot.callback_query_handler(func=lambda call: call.data.startswith('select_'))
def user_pays(call):
    bot.answer_callback_query(call.id)
    _, ch_id, mins = call.data.split('_')
    ch_data = channels_col.find_one({"channel_id": int(ch_id)})
    if not ch_data:
        bot.send_message(call.message.chat.id, "❌ Channel not found.")
        return

    price = ch_data['plans'][mins]
    label = format_duration(mins)
    cfg = get_tier_config(mins)

    if cfg["limit"] is None:
        batch_perk = f"₹{cfg['price']}/batch (Unlimited ♾️)"
    elif cfg["limit"] > 0:
        batch_perk = f"₹{cfg['price']}/batch (Max {cfg['limit']} Batches)"
    else:
        batch_perk = f"₹{NON_VIP_BATCH_PRICE}/batch"

    # Save last selected order so even if user directly sends screenshot without tapping button, bot captures it!
    set_user_pay_state(call.from_user.id, {
        "kind": "vip",
        "awaiting_proof": False,
        "ch_id": int(ch_id),
        "mins": int(mins),
        "price": price,
        "label": label,
        "ch_name": ch_data["name"]
    })

    qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=300x300&data=upi://pay?pa={UPI_ID}%26am={price}%26cu=INR"

    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("✅ I Have Paid (Send Screenshot / UTR Here)", callback_data=f"paid_{ch_id}_{mins}"))
    markup.add(InlineKeyboardButton("⭐ Outside India? Pay with Telegram Stars", callback_data=f"stars_menu_{ch_id}"))
    markup.add(InlineKeyboardButton("📞 Need Help? Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}"))

    caption = (
        f"📦 <b>Plan:</b> {esc(label)} VIP\n"
        f"💰 <b>Price:</b> ₹{esc(price)} (India UPI)\n"
        f"🎟 <b>Extra Batch Perk:</b> {esc(batch_perk)}\n"
        f"📲 <b>UPI ID:</b> <code>{esc(UPI_ID)}</code>\n\n"
        f"📌 <b>Easy Payment Steps (No DM Needed!):</b>\n"
        f"1️⃣ Scan the QR code or pay ₹{esc(price)} on the UPI ID above.\n"
        f"2️⃣ Tap <b>'✅ I Have Paid'</b> below aur apna <b>Payment Screenshot</b> (ya 12-digit <b>UTR Number</b>) seedha <b>yahin isi bot me</b> bhej do!\n"
        f"3️⃣ Admin verify karte hi aapka VIP link <b>yahin bot me</b> aa jayega."
    )

    bot.send_photo(call.message.chat.id, qr_url, caption=caption, reply_markup=markup, parse_mode="HTML")

@bot.callback_query_handler(func=lambda call: call.data.startswith('paid_'))
def admin_notify(call):
    bot.answer_callback_query(call.id)
    _, ch_id, mins = call.data.split('_')
    ch_data = channels_col.find_one({"channel_id": int(ch_id)})
    if not ch_data:
        bot.send_message(call.message.chat.id, "❌ Channel not found.")
        return

    price = ch_data['plans'][mins]
    label = format_duration(mins)

    set_user_pay_state(call.from_user.id, {
        "kind": "vip",
        "awaiting_proof": True,
        "ch_id": int(ch_id),
        "mins": int(mins),
        "price": price,
        "label": label,
        "ch_name": ch_data["name"]
    })

    markup = InlineKeyboardMarkup().add(
        InlineKeyboardButton("❌ Cancel", callback_data="cancel_pay")
    )
    bot.send_message(
        call.message.chat.id,
        f"📸 <b>Send Payment Proof Right Here!</b>\n\n"
        f"📦 <b>Selected Plan:</b> {esc(label)} VIP (₹{esc(price)})\n\n"
        f"👉 Ab apna <b>Payment Screenshot (Photo)</b> seedha isi bot chat me bhejo.\n"
        f"💡 <i>Agar aapke app me screenshot block hai, toh sirf apna <b>12-digit UTR / Transaction ID</b> aur Payment App ka naam type karke bhej do!</i>\n\n"
        f"✅ <i>Kisi ko alag se DM karne ki zaroorat nahi hai.</i>",
        reply_markup=markup,
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith('vapp_') and call.from_user.id == ADMIN_ID)
def approve_vip_req(call):
    bot.answer_callback_query(call.id)
    req_id = call.data.split('_')[1]
    req = vip_requests_col.find_one_and_update(
        {"req_id": req_id, "status": "pending"},
        {"$set": {"status": "approved", "processed_at": datetime.now().timestamp()}}
    )
    if not req:
        existing = vip_requests_col.find_one({"req_id": req_id})
        st = existing["status"] if existing else "not found"
        bot.send_message(ADMIN_ID, f"⚠️ VIP request already processed ({st}).")
        return

    u_id = int(req["user_id"])
    ch_id = int(req["channel_id"])
    mins = int(req["mins"])

    try:
        invite_link, label, quota_msg = grant_vip_access(u_id, ch_id, mins)
        bot.send_message(
            u_id,
            f"🥳 <b>Payment Approved!</b>\n\n"
            f"📦 <b>Subscription:</b> {esc(label)} VIP\n"
            f"{quota_msg}"
            f"🔗 <b>Join Link:</b> {invite_link}\n\n"
            f"⚠️ Note: This link is for one-time use and your access will expire in {esc(label)}. "
            f"(If you are already in the channel, your upgraded plan &amp; batch quota are now active!)",
            parse_mode="HTML"
        )
        update_admin_msg(call, f"✅ Approved VIP user {u_id} for {label} (Batch quota reset).")
    except Exception as e:
        vip_requests_col.update_one({"req_id": req_id}, {"$set": {"status": "pending"}})
        bot.send_message(ADMIN_ID, f"❌ Error approving VIP: {e}")

@bot.callback_query_handler(func=lambda call: call.data.startswith('vrej_') and call.from_user.id == ADMIN_ID)
def reject_vip_req(call):
    bot.answer_callback_query(call.id)
    req_id = call.data.split('_')[1]
    req = vip_requests_col.find_one_and_update(
        {"req_id": req_id, "status": "pending"},
        {"$set": {"status": "rejected", "processed_at": datetime.now().timestamp()}}
    )
    if not req:
        bot.send_message(ADMIN_ID, "⚠️ VIP request already processed.")
        return

    u_id = int(req["user_id"])
    ch_id = int(req["channel_id"])
    mins = int(req["mins"])
    try:
        u_markup = InlineKeyboardMarkup()
        u_markup.add(InlineKeyboardButton("📸 Re-send Clear Screenshot / UTR Here", callback_data=f"paid_{ch_id}_{mins}"))
        u_markup.add(InlineKeyboardButton("📞 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}"))
        bot.send_message(
            u_id,
            "❌ Your VIP payment proof could not be verified (screenshot/UTR unclear or payment not received yet).\n\n"
            "💡 If you already paid, do NOT pay again — tap below to send a clear screenshot or 12-digit UTR number right here in this bot.",
            reply_markup=u_markup
        )
        update_admin_msg(call, f"❌ Rejected VIP payment for user {u_id}.")
    except Exception as e:
        bot.send_message(ADMIN_ID, f"❌ Error: {e}")

# Backward compatibility for old VIP approval/rejection buttons already in Admin chat
@bot.callback_query_handler(func=lambda call: call.data.startswith('app_') and call.from_user.id == ADMIN_ID)
def approve_now(call):
    bot.answer_callback_query(call.id)
    _, u_id, ch_id, mins = call.data.split('_')
    u_id, ch_id, mins = int(u_id), int(ch_id), int(mins)

    try:
        invite_link, label, quota_msg = grant_vip_access(u_id, ch_id, mins)
        bot.send_message(
            u_id,
            f"🥳 <b>Payment Approved!</b>\n\n"
            f"📦 <b>Subscription:</b> {esc(label)} VIP\n"
            f"{quota_msg}"
            f"🔗 <b>Join Link:</b> {invite_link}\n\n"
            f"⚠️ Note: This link is for one-time use and your access will expire in {esc(label)}. "
            f"(If you are already in the channel, your upgraded plan &amp; batch quota are now active!)",
            parse_mode="HTML"
        )
        update_admin_msg(call, f"✅ Approved VIP user {u_id} for {label} (Batch quota reset).")
    except Exception as e:
        bot.send_message(ADMIN_ID, f"❌ Error: {e}")

@bot.callback_query_handler(func=lambda call: call.data.startswith('rej_') and call.from_user.id == ADMIN_ID)
def reject_now(call):
    bot.answer_callback_query(call.id)
    u_id = int(call.data.split('_')[1])
    try:
        u_markup = InlineKeyboardMarkup().add(
            InlineKeyboardButton("📞 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}")
        )
        bot.send_message(
            u_id,
            "❌ Your payment could not be verified. Please select your plan again via /start and send a clear screenshot or 12-digit UTR directly inside this bot.",
            reply_markup=u_markup
        )
        update_admin_msg(call, f"❌ Rejected VIP payment for user {u_id}.")
    except Exception as e:
        bot.send_message(ADMIN_ID, f"❌ Error: {e}")

# --- ADMIN: EXTRA & BONUS EPISODES MANAGEMENT (FLEXIBLE COUNT) ---

@bot.message_handler(commands=['addep'], func=lambda m: m.from_user.id == ADMIN_ID)
def addep_start(message):
    with state_lock:
        admin_states.pop(ADMIN_ID, None)

    markup = InlineKeyboardMarkup()
    for s in series_col.find({}):
        markup.add(InlineKeyboardButton(f"📺 {s['name']}", callback_data=f"addep_s_{s['series_id']}"))
    markup.add(InlineKeyboardButton("➕ Add New Series", callback_data="addep_newseries"))

    bot.send_message(
        ADMIN_ID,
        "🎬 <b>Upload Episode / Bonus Batch</b>\n\n"
        "Isme tum <b>1, 2, 3, ya 3+1 (4)</b> jitne chahe utne videos ek batch me daal sakte ho.\n\n"
        "Select a Series or add a new one:",
        reply_markup=markup,
        parse_mode="HTML"
    )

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
        f"📺 Series: <b>{esc(s_data['name'])}</b>\n\n"
        f"✍️ Ab Batch ka naam likh kar bhejo (Example: <code>Ep 11 - 13</code>, <code>Ep 11 - 13 + Bonus</code>, ya <code>Bonus Ep 1</code>):",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "addep_save" and call.from_user.id == ADMIN_ID)
def cb_addep_save(call):
    bot.answer_callback_query(call.id)
    save_current_admin_batch(call.message.chat.id)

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
        ep_count = len(b.get("files", []))
        markup.add(InlineKeyboardButton(f"🗑 Delete: {b['batch_name']} ({ep_count} Ep)", callback_data=f"delb_{b['batch_id']}"))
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

# --- USER: BUY EXTRA EPISODES FLOW (UPI IN-BOT PROOF + TELEGRAM STARS) ---

def show_series_menu(chat_id, user_id, edit_msg_id=None):
    info = get_user_batch_info(user_id)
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

    quota_line = format_quota_line(info)
    if info["quota_exhausted"]:
        tip_line = "\n⚠️ <i>Your discounted batch limit for this plan is used up. Buy at ₹59 / 60 ⭐ or upgrade your VIP plan!</i>"
    elif not info["is_vip"]:
        tip_line = "\n💡 <i>Tip: Join VIP Membership to get episode batches starting from just ₹6 (10 ⭐)!</i>"
    else:
        tip_line = ""

    text = (
        f"🎬 <b>Buy Extra &amp; Bonus Episodes</b>\n\n"
        f"🏷 <b>Your Plan:</b> {esc(info['tier_label'])}\n"
        f"{quota_line}"
        f"💰 <b>Your Price:</b> ₹{info['price']} (India UPI) | <b>{info['stars_price']} ⭐</b> (Outside India)"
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
    batches = list(batches_col.find({"series_id": s_id}))

    markup = InlineKeyboardMarkup()
    for b in batches:
        ep_count = len(b.get("files", []))
        markup.add(InlineKeyboardButton(
            f"📦 {b['batch_name']} ({ep_count} Ep) — ₹{info['price']} / {info['stars_price']} ⭐",
            callback_data=f"epb_{b['batch_id']}"
        ))
    if info["quota_exhausted"] and info["channel_id"]:
        markup.add(InlineKeyboardButton("⬆️ Upgrade VIP Plan", callback_data=f"vip_menu_{info['channel_id']}"))
    markup.add(InlineKeyboardButton("⬅️ Back to Series", callback_data="ep_menu_back"))

    quota_line = format_quota_line(info)
    bot.edit_message_text(
        f"📺 <b>Series:</b> {esc(s_data['name'])}\n"
        f"🏷 <b>Your Tier:</b> {esc(info['tier_label'])}\n"
        f"{quota_line}\n"
        f"👇 Select a Batch to buy:",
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
    stars_price = info["stars_price"]
    ep_count = len(b_data.get("files", []))
    ep_label = format_ep_count(ep_count)

    # Save last selected batch so even direct screenshot upload works cleanly
    set_user_pay_state(call.from_user.id, {
        "kind": "ep",
        "awaiting_proof": False,
        "batch_id": b_id,
        "quoted_price": price,
        "series_name": b_data["series_name"],
        "batch_name": b_data["batch_name"]
    })

    qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=300x300&data=upi://pay?pa={UPI_ID}%26am={price}%26cu=INR"

    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton(f"⭐ Pay {stars_price} Stars (Outside India / Instant)", callback_data=f"stars_ep_{b_id}"))
    markup.add(InlineKeyboardButton("✅ I Have Paid (Send Screenshot / UTR Here)", callback_data=f"eppaid_{b_id}_{price}"))
    markup.add(InlineKeyboardButton("📞 Need Help? Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}"))
    if info["quota_exhausted"] and info["channel_id"]:
        markup.add(InlineKeyboardButton("⬆️ Upgrade VIP for Discount", callback_data=f"vip_menu_{info['channel_id']}"))

    quota_line = format_quota_line(info)
    caption = (
        f"📺 <b>Series:</b> {esc(b_data['series_name'])}\n"
        f"📦 <b>Batch:</b> {esc(b_data['batch_name'])} ({ep_label})\n"
        f"🏷 <b>Your Plan:</b> {esc(info['tier_label'])}\n"
        f"{quota_line}"
        f"💰 <b>India UPI Price:</b> ₹{price}\n"
        f"⭐ <b>Outside India (Stars):</b> {stars_price} Stars (Instant Delivery)\n"
        f"📲 <b>UPI ID:</b> <code>{esc(UPI_ID)}</code>\n\n"
        f"🌍 <b>Outside India (PK / BD / USA)?</b> Tap <b>'⭐ Pay {stars_price} Stars'</b> below for instant auto-delivery!\n\n"
        f"🇮🇳 <b>India UPI Steps (No DM Needed!):</b>\n"
        f"1️⃣ Scan QR or pay ₹{price} on UPI ID above.\n"
        f"2️⃣ Tap <b>'✅ I Have Paid'</b> below aur apna <b>Payment Screenshot</b> (ya 12-digit <b>UTR Number</b>) seedha <b>yahin isi bot me</b> bhej do!"
    )

    bot.send_photo(call.message.chat.id, qr_url, caption=caption, reply_markup=markup, parse_mode="HTML")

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
    info = get_user_batch_info(user.id)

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

    set_user_pay_state(user.id, {
        "kind": "ep",
        "awaiting_proof": True,
        "batch_id": b_id,
        "quoted_price": info["price"],
        "series_name": b_data["series_name"],
        "batch_name": b_data["batch_name"]
    })

    markup = InlineKeyboardMarkup().add(
        InlineKeyboardButton("❌ Cancel", callback_data="cancel_pay")
    )
    bot.send_message(
        call.message.chat.id,
        f"📸 <b>Send Payment Proof Right Here!</b>\n\n"
        f"📺 <b>Series:</b> {esc(b_data['series_name'])}\n"
        f"📦 <b>Batch:</b> {esc(b_data['batch_name'])} (₹{info['price']})\n\n"
        f"👉 Ab apna <b>Payment Screenshot (Photo)</b> seedha isi bot chat me bhejo.\n"
        f"💡 <i>Agar aapke app me screenshot block hai, toh sirf apna <b>12-digit UTR / Transaction ID</b> aur Payment App ka naam type karke bhej do!</i>\n\n"
        f"✅ <i>Kisi ko alag se DM karne ki zaroorat nahi hai.</i>",
        reply_markup=markup,
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith('epapp_') and call.from_user.id == ADMIN_ID)
def cb_ep_approve(call):
    bot.answer_callback_query(call.id)
    parts = call.data.split('_')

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
        req = None
        u_id = int(parts[1])
        b_id = parts[2]

    b_data = batches_col.find_one({"batch_id": b_id})
    if not b_data:
        if req:
            ep_requests_col.update_one({"req_id": req["req_id"]}, {"$set": {"status": "failed"}})
        bot.send_message(ADMIN_ID, "❌ Batch database me nahi mila (shayad delete ho gaya).")
        return

    files = b_data.get("files", [])
    ep_count = len(files)
    ep_label = format_ep_count(ep_count)
    try:
        bot.send_message(
            u_id,
            f"🥳 <b>Payment Approved!</b>\n\n"
            f"📺 <b>Series:</b> {esc(b_data['series_name'])}\n"
            f"📦 <b>Batch:</b> {esc(b_data['batch_name'])} ({ep_label})\n\n"
            f"🎬 Sending your {ep_label.lower()} below...",
            parse_mode="HTML"
        )

        for idx, f in enumerate(files, start=1):
            cap = f.get('caption') or f"{b_data['series_name']} | {b_data['batch_name']} (File {idx}/{ep_count})"
            if f['type'] == 'video':
                bot.send_video(u_id, f['file_id'], caption=cap, protect_content=True)
            else:
                bot.send_document(u_id, f['file_id'], caption=cap, protect_content=True)

        if req and req.get("is_discounted") and req.get("sub_id"):
            users_col.update_one(
                {"_id": req["sub_id"], "cycle_id": req.get("cycle_id")},
                {"$inc": {"discounted_batches_used": 1}}
            )

        update_admin_msg(
            call,
            f"✅ Approved & sent {ep_label} ({b_data['series_name']} - {b_data['batch_name']}) to user {u_id}."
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
        b_id = req.get("batch_id")
        price = req.get("price")
    else:
        u_id = int(parts[1])
        b_id = None
        price = None

    try:
        u_markup = InlineKeyboardMarkup()
        if b_id and price is not None:
            u_markup.add(InlineKeyboardButton("📸 Re-send Clear Screenshot / UTR Here", callback_data=f"eppaid_{b_id}_{price}"))
        u_markup.add(InlineKeyboardButton("📞 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME}"))
        bot.send_message(
            u_id,
            "❌ Your episode batch payment proof could not be verified (screenshot/UTR unclear or payment not received yet).\n\n"
            "💡 If you already paid, do NOT pay again — tap below to send a clear screenshot or 12-digit UTR number right here in this bot.",
            reply_markup=u_markup
        )
        update_admin_msg(call, f"❌ Rejected episode payment for user {u_id}.")
    except Exception as e:
        bot.send_message(ADMIN_ID, f"❌ Error: {e}")

# --- USER DIRECT IN-BOT PAYMENT PROOF HANDLERS (PHOTO / DOCUMENT / UTR TEXT) ---

@bot.message_handler(
    func=lambda m: m.from_user.id != ADMIN_ID,
    content_types=['photo', 'document']
)
def handle_user_proof_media(message):
    user = message.from_user
    state = get_user_pay_state(user.id)
    now = datetime.now().timestamp()

    # Accept media if user tapped 'I Have Paid' OR viewed a QR code within the last 2 hours
    if not state or (not state.get("awaiting_proof") and (now - float(state.get("updated_at", 0)) > 7200)):
        markup = InlineKeyboardMarkup()
        first_ch = channels_col.find_one({})
        if first_ch:
            markup.add(InlineKeyboardButton(f"👑 Select VIP Plan", callback_data=f"vip_menu_{first_ch['channel_id']}"))
        markup.add(InlineKeyboardButton("🎬 Select Extra Episodes", callback_data="ep_menu"))
        bot.send_message(
            message.chat.id,
            "👇 Pehle neeche se apna <b>VIP Plan</b> ya <b>Extra Episode Batch</b> select karo, phir apna payment screenshot yahan bhejo:",
            reply_markup=markup,
            parse_mode="HTML"
        )
        return

    if message.photo:
        proof_type = "photo"
        proof_file_id = message.photo[-1].file_id
        proof_text = message.caption or ""
    elif message.document:
        proof_type = "document"
        proof_file_id = message.document.file_id
        proof_text = message.caption or ""
    else:
        return

    if state.get("kind") == "vip":
        submit_vip_proof(user, message.chat.id, state, proof_type, proof_file_id, proof_text)
    elif state.get("kind") == "ep":
        submit_ep_proof(user, message.chat.id, state, proof_type, proof_file_id, proof_text)

@bot.message_handler(
    func=lambda m: m.from_user.id != ADMIN_ID and not (m.text or '').startswith('/'),
    content_types=['text']
)
def handle_user_proof_text(message):
    user = message.from_user
    state = get_user_pay_state(user.id)
    text_clean = (message.text or "").strip()

    if state and state.get("awaiting_proof"):
        if state.get("kind") == "vip":
            submit_vip_proof(user, message.chat.id, state, "text", None, text_clean)
            return
        elif state.get("kind") == "ep":
            submit_ep_proof(user, message.chat.id, state, "text", None, text_clean)
            return

    # If user didn't tap "I Have Paid" yet, check if they sent a 10+ digit UTR number right after viewing QR
    digits_only = re.sub(r'\D', '', text_clean)
    now = datetime.now().timestamp()
    if state and len(digits_only) >= 10 and (now - float(state.get("updated_at", 0)) <= 7200):
        if state.get("kind") == "vip":
            submit_vip_proof(user, message.chat.id, state, "text", None, text_clean)
            return
        elif state.get("kind") == "ep":
            submit_ep_proof(user, message.chat.id, state, "text", None, text_clean)
            return

    markup = InlineKeyboardMarkup()
    first_ch = channels_col.find_one({})
    if first_ch:
        markup.add(InlineKeyboardButton(f"👑 Join {first_ch['name']} (India UPI)", callback_data=f"vip_menu_{first_ch['channel_id']}"))
        markup.add(InlineKeyboardButton("⭐ Outside India (Stars)", callback_data=f"stars_menu_{first_ch['channel_id']}"))
    markup.add(InlineKeyboardButton("🎬 Buy Extra Episodes", callback_data="ep_menu"))
    bot.send_message(
        message.chat.id,
        "👇 Please choose an option below (ya agar aapne abhi pay kiya hai, toh apna plan select karke <b>'✅ I Have Paid'</b> dabao aur screenshot/UTR yahan bhejo):",
        reply_markup=markup,
        parse_mode="HTML"
    )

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
                f"✅ Series <b>{esc(s_name)}</b> created!\n\n"
                f"✍️ Ab Batch ka naam likh kar bhejo (Example: <code>Ep 11 - 13</code>, <code>Ep 11 - 13 + Bonus</code>, ya <code>Bonus Ep 1</code>):",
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
                f"📤 Ab is batch ke <b>videos</b> yahan bhejo ya forward karo (1, 2, 3, ya 4+ jitne chahiye, order me).\n\n"
                f"Jab saare videos bhej do, tab neeche aane wala <b>'✅ Save Batch'</b> button dabao (ya /done bhejo).\n"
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

    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton(f"✅ Save Batch ({format_ep_count(count)})", callback_data="addep_save"))
    bot.send_message(
        ADMIN_ID,
        f"✅ Video {count} added! Aur episode/bonus video bhejo, ya complete ho gaya ho toh <b>Save Batch</b> dabao (ya /done bhejo).",
        reply_markup=markup,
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
