import asyncio
import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta
from typing import Optional

import aiohttp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
    ConversationHandler,
)

# ─── CONFIG ───────────────────────────────────────────────────────────────────
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "8357029987:AAFbPPBISr4-UThhDUX2qloPpBwrE1oHS50")
TP_TOKEN = os.getenv("TP_TOKEN", "5241d5bb2fe3a51d45fde183bc69044b")
TP_BASE = "https://api.travelpayouts.com/v1"
CHECK_INTERVAL = 1800  # 30 dəqiqədən bir yoxla

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ─── DATABASE ─────────────────────────────────────────────────────────────────
def init_db():
    conn = sqlite3.connect("flights.db")
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            origin TEXT,
            destination TEXT,
            max_price REAL,
            currency TEXT DEFAULT 'EUR',
            date_from TEXT,
            date_to TEXT,
            direct_only INTEGER DEFAULT 0,
            active INTEGER DEFAULT 1,
            created_at TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS sent_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            alert_id INTEGER,
            flight_key TEXT,
            sent_at TEXT
        )
    """)
    conn.commit()
    conn.close()

def get_db():
    return sqlite3.connect("flights.db")

# ─── AIRPORT CODES ────────────────────────────────────────────────────────────
POPULAR_AIRPORTS = {
    "Bakı": "GYD",
    "Roma": "FCO",
    "Budapest": "BUD",
    "Dubai": "DXB",
    "Istanbul": "IST",
    "London": "LHR",
    "Paris": "CDG",
    "Berlin": "BER",
    "Amsterdam": "AMS",
    "Madrid": "MAD",
    "Barcelona": "BCN",
    "Moskva": "SVO",
    "Antalya": "AYT",
    "Münhen": "MUC",
    "Varşava": "WAW",
    "Prag": "PRG",
    "Vyana": "VIE",
    "Tbilisi": "TBS",
    "Kiev": "KBP",
    "Doha": "DOH",
}

def city_to_iata(city: str) -> str:
    city = city.strip()
    if len(city) == 3 and city.isupper():
        return city
    for name, code in POPULAR_AIRPORTS.items():
        if name.lower() == city.lower():
            return code
    return city.upper()[:3]

# ─── FLIGHT API ───────────────────────────────────────────────────────────────
async def fetch_cheap_flights(origin, destination, depart_date=None, return_date=None, currency="EUR"):
    """Travelpayouts API-dən ucuz biletlər çək"""
    url = f"{TP_BASE}/prices/cheap"
    params = {
        "origin": origin,
        "destination": destination if destination != "ANY" else "",
        "currency": currency,
        "token": TP_TOKEN,
    }
    if depart_date:
        params["depart_date"] = depart_date
    if return_date:
        params["return_date"] = return_date

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return data.get("data", {})
    except Exception as e:
        logger.error(f"API xətası: {e}")
    return {}

async def fetch_latest_prices(origin, destination, currency="EUR"):
    """Ən son qiymətlər"""
    url = f"{TP_BASE}/prices/latest"
    params = {
        "origin": origin,
        "destination": destination if destination != "ANY" else "",
        "currency": currency,
        "token": TP_TOKEN,
        "limit": 20,
        "sorting": "price",
        "one_way": True,
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return data.get("data", [])
    except Exception as e:
        logger.error(f"API xətası: {e}")
    return []

# ─── CONVERSATION STATES ──────────────────────────────────────────────────────
(
    MAIN_MENU,
    ADD_ALERT_ORIGIN,
    ADD_ALERT_DEST,
    ADD_ALERT_PRICE,
    ADD_ALERT_CURRENCY,
    ADD_ALERT_DATE_FROM,
    ADD_ALERT_DATE_TO,
    ADD_ALERT_DIRECT,
    SEARCH_ORIGIN,
    SEARCH_DEST,
    SEARCH_DATE,
) = range(11)

# ─── KEYBOARDS ────────────────────────────────────────────────────────────────
def main_menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔔 Yeni Xəbərdarlıq Əlavə Et", callback_data="add_alert")],
        [InlineKeyboardButton("📋 Mənim Xəbərdarlıqlarım", callback_data="my_alerts")],
        [InlineKeyboardButton("🔍 İndi Axtarış Et", callback_data="search_now")],
        [InlineKeyboardButton("📊 Ən Ucuz Biletlər (Bakıdan)", callback_data="cheapest_from_baku")],
        [InlineKeyboardButton("ℹ️ Kömək", callback_data="help")],
    ])

def currency_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💶 EUR", callback_data="curr_EUR"),
            InlineKeyboardButton("💵 USD", callback_data="curr_USD"),
            InlineKeyboardButton("💷 GBP", callback_data="curr_GBP"),
        ],
        [InlineKeyboardButton("🔙 Geri", callback_data="back_main")],
    ])

def direct_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✈️ Birbaşa uçuş", callback_data="direct_yes"),
            InlineKeyboardButton("🔄 Fərq etməz", callback_data="direct_no"),
        ],
    ])

def cancel_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("❌ Ləğv et", callback_data="back_main")]
    ])

# ─── HANDLERS ─────────────────────────────────────────────────────────────────
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    text = (
        f"✈️ *Salam, {user.first_name}!*\n\n"
        "Mən sizin üçün 7/24 ucuz aviabilet axtarıram!\n\n"
        "🔔 İstiqamət və qiymət həddi təyin edin\n"
        "📩 Bilet ucuzlaşan kimi sizə bildiriş göndərirəm\n"
        "🌍 Bakıdan dünyanın istənilən şəhərinə\n\n"
        "Nə etmək istərdiniz?"
    )
    if update.message:
        await update.message.reply_text(text, parse_mode="Markdown", reply_markup=main_menu_keyboard())
    else:
        await update.callback_query.edit_message_text(text, parse_mode="Markdown", reply_markup=main_menu_keyboard())
    return MAIN_MENU

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "back_main":
        return await start(update, context)

    elif data == "add_alert":
        airports_text = "\n".join([f"• {city}: `{code}`" for city, code in POPULAR_AIRPORTS.items()])
        await query.edit_message_text(
            f"🛫 *Haradan uçacaqsınız?*\n\n"
            f"Şəhər adı və ya IATA kodu yazın:\n\n"
            f"{airports_text}\n\n"
            f"Məs: `Bakı` və ya `GYD`",
            parse_mode="Markdown",
            reply_markup=cancel_keyboard()
        )
        return ADD_ALERT_ORIGIN

    elif data == "my_alerts":
        return await show_my_alerts(update, context)

    elif data == "search_now":
        await query.edit_message_text(
            "🔍 *Axtarış*\n\nHaradan uçacaqsınız? (məs: Bakı)",
            parse_mode="Markdown",
            reply_markup=cancel_keyboard()
        )
        return SEARCH_ORIGIN

    elif data == "cheapest_from_baku":
        await query.edit_message_text("⏳ Bakıdan ən ucuz biletlər axtarılır...")
        flights = await fetch_latest_prices("GYD", "ANY")
        if not flights:
            await query.edit_message_text(
                "😔 Hazırda məlumat tapılmadı. Bir az sonra yenidən cəhd edin.",
                reply_markup=main_menu_keyboard()
            )
            return MAIN_MENU

        text = "✈️ *Bakıdan ən ucuz biletlər:*\n\n"
        for f in flights[:10]:
            dest = f.get("destination", "?")
            price = f.get("price", "?")
            date = f.get("depart_date", "?")
            airline = f.get("airline", "?")
            link = f"https://www.aviasales.com/search/GYD{dest}1"
            text += f"🏙 *{dest}* — {price} EUR\n📅 {date} | ✈️ {airline}\n🔗 [Bilet al]({link})\n\n"

        await query.edit_message_text(text, parse_mode="Markdown", reply_markup=main_menu_keyboard(), disable_web_page_preview=True)
        return MAIN_MENU

    elif data == "help":
        text = (
            "ℹ️ *Necə istifadə etməli?*\n\n"
            "1️⃣ *Xəbərdarlıq əlavə et* — İstiqamət, qiymət həddi və tarix seçin\n"
            "2️⃣ *Bot 7/24 izləyir* — Qiymət düşən kimi sizə bildiriş göndərəcəm\n"
            "3️⃣ *Bilet linkini* alırsınız — Birbaşa alış-verişə keçin\n\n"
            "💡 *İpuçları:*\n"
            "• `Bakı` əvəzinə `GYD` yaza bilərsiniz\n"
            "• `ANY` yazaraq hər yerə axtarış edə bilərsiniz\n"
            "• Tarix sahəsini boş buraxsanız — bütün tarixlər axtarılır\n\n"
            "📞 Sualınız var? @your_support_username"
        )
        await query.edit_message_text(text, parse_mode="Markdown", reply_markup=main_menu_keyboard())
        return MAIN_MENU

    elif data.startswith("curr_"):
        context.user_data["currency"] = data.split("_")[1]
        await query.edit_message_text(
            f"📅 *Hansı tarixdən?*\n\nFormat: `2025-06-01`\nBoş buraxmaq üçün: `yox` yazın",
            parse_mode="Markdown",
            reply_markup=cancel_keyboard()
        )
        return ADD_ALERT_DATE_FROM

    elif data == "direct_yes":
        context.user_data["direct_only"] = 1
        return await save_alert(update, context)

    elif data == "direct_no":
        context.user_data["direct_only"] = 0
        return await save_alert(update, context)

    elif data.startswith("delete_alert_"):
        alert_id = int(data.split("_")[2])
        db = get_db()
        db.execute("UPDATE alerts SET active=0 WHERE id=?", (alert_id,))
        db.commit()
        db.close()
        await query.answer("✅ Xəbərdarlıq silindi!")
        return await show_my_alerts(update, context)

    return MAIN_MENU

async def show_my_alerts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = update.effective_user.id
    db = get_db()
    alerts = db.execute(
        "SELECT id, origin, destination, max_price, currency, date_from, date_to, direct_only FROM alerts WHERE user_id=? AND active=1",
        (user_id,)
    ).fetchall()
    db.close()

    if not alerts:
        await query.edit_message_text(
            "📋 *Aktiv xəbərdarlığınız yoxdur.*\n\nYeni xəbərdarlıq əlavə edin!",
            parse_mode="Markdown",
            reply_markup=main_menu_keyboard()
        )
        return MAIN_MENU

    text = "📋 *Aktiv Xəbərdarlıqlarınız:*\n\n"
    buttons = []
    for a in alerts:
        aid, origin, dest, max_price, currency, df, dt, direct = a
        dest_text = dest if dest != "ANY" else "Hər yer"
        direct_text = "✈️ Birbaşa" if direct else "🔄 Hər cür"
        date_text = f"{df or '?'} → {dt or '?'}"
        text += f"🔔 *{origin} → {dest_text}*\n💰 Max: {max_price} {currency} | {direct_text}\n📅 {date_text}\n\n"
        buttons.append([InlineKeyboardButton(f"🗑 Sil: {origin}→{dest_text}", callback_data=f"delete_alert_{aid}")])

    buttons.append([InlineKeyboardButton("🔙 Ana Menyu", callback_data="back_main")])
    await query.edit_message_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(buttons))
    return MAIN_MENU

# ─── ADD ALERT CONVERSATION ───────────────────────────────────────────────────
async def alert_origin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    iata = city_to_iata(text)
    context.user_data["origin"] = iata
    await update.message.reply_text(
        f"✅ Kalkış: *{iata}*\n\n🛬 *Haraya uçacaqsınız?*\n\nŞəhər adı, IATA kodu, ya da hər yerə üçün `ANY` yazın",
        parse_mode="Markdown",
        reply_markup=cancel_keyboard()
    )
    return ADD_ALERT_DEST

async def alert_dest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    iata = "ANY" if text.upper() == "ANY" else city_to_iata(text)
    context.user_data["destination"] = iata
    dest_text = "Hər yer 🌍" if iata == "ANY" else f"*{iata}*"
    await update.message.reply_text(
        f"✅ Gediş: {dest_text}\n\n💰 *Maksimum qiymət?*\n\nSərhədi keçən kimi bildiriş göndərəcəm.\nMəs: `50` (rəqəm yazın)",
        parse_mode="Markdown",
        reply_markup=cancel_keyboard()
    )
    return ADD_ALERT_PRICE

async def alert_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        price = float(update.message.text.strip())
        context.user_data["max_price"] = price
        await update.message.reply_text(
            f"✅ Max qiymət: *{price}*\n\n💱 *Hansı valyuta?*",
            parse_mode="Markdown",
            reply_markup=currency_keyboard()
        )
        return ADD_ALERT_CURRENCY
    except ValueError:
        await update.message.reply_text("❌ Zəhmət olmasa rəqəm yazın. Məs: `50`", parse_mode="Markdown")
        return ADD_ALERT_PRICE

async def alert_date_from(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    context.user_data["date_from"] = None if text.lower() in ["yox", "-", ""] else text
    await update.message.reply_text(
        "📅 *Hansı tarixə qədər?*\n\nFormat: `2025-09-30`\nBoş buraxmaq üçün: `yox` yazın",
        parse_mode="Markdown",
        reply_markup=cancel_keyboard()
    )
    return ADD_ALERT_DATE_TO

async def alert_date_to(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    context.user_data["date_to"] = None if text.lower() in ["yox", "-", ""] else text
    await update.message.reply_text(
        "✈️ *Uçuş növü?*",
        parse_mode="Markdown",
        reply_markup=direct_keyboard()
    )
    return ADD_ALERT_DIRECT

async def save_alert(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = update.effective_user.id
    ud = context.user_data

    db = get_db()
    db.execute(
        "INSERT INTO alerts (user_id, origin, destination, max_price, currency, date_from, date_to, direct_only, active, created_at) VALUES (?,?,?,?,?,?,?,?,1,?)",
        (
            user_id,
            ud.get("origin"),
            ud.get("destination"),
            ud.get("max_price"),
            ud.get("currency", "EUR"),
            ud.get("date_from"),
            ud.get("date_to"),
            ud.get("direct_only", 0),
            datetime.now().isoformat(),
        )
    )
    db.commit()
    db.close()

    dest_text = "Hər yer 🌍" if ud.get("destination") == "ANY" else ud.get("destination")
    text = (
        f"✅ *Xəbərdarlıq yaradıldı!*\n\n"
        f"🛫 {ud.get('origin')} → {dest_text}\n"
        f"💰 Max: {ud.get('max_price')} {ud.get('currency', 'EUR')}\n"
        f"📅 {ud.get('date_from') or 'İstənilən tarix'} → {ud.get('date_to') or 'İstənilən tarix'}\n"
        f"✈️ {'Yalnız birbaşa' if ud.get('direct_only') else 'Bütün uçuşlar'}\n\n"
        f"🔍 Bot indi izləməyə başlayır! Bilet ucuzlaşan kimi sizə bildiriş göndərəcəyəm."
    )
    await query.edit_message_text(text, parse_mode="Markdown", reply_markup=main_menu_keyboard())
    context.user_data.clear()
    return MAIN_MENU

# ─── SEARCH NOW ───────────────────────────────────────────────────────────────
async def search_origin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    iata = city_to_iata(update.message.text.strip())
    context.user_data["s_origin"] = iata
    await update.message.reply_text(
        f"✅ Kalkış: *{iata}*\n\n🛬 Gediş şəhəri? (`ANY` — hər yerə)",
        parse_mode="Markdown",
        reply_markup=cancel_keyboard()
    )
    return SEARCH_DEST

async def search_dest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    iata = "ANY" if text.upper() == "ANY" else city_to_iata(text)
    context.user_data["s_dest"] = iata
    await update.message.reply_text(
        f"✅ Gediş: *{iata if iata != 'ANY' else 'Hər yer'}*\n\n📅 Tarix? (məs: `2025-07-15`) ya da `yox`",
        parse_mode="Markdown",
        reply_markup=cancel_keyboard()
    )
    return SEARCH_DATE

async def search_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    date = None if text.lower() in ["yox", "-", ""] else text
    origin = context.user_data.get("s_origin", "GYD")
    dest = context.user_data.get("s_dest", "ANY")

    await update.message.reply_text("⏳ Axtarılır...")
    flights = await fetch_latest_prices(origin, dest)

    if not flights:
        await update.message.reply_text(
            "😔 Bu istiqamətdə hazırda məlumat tapılmadı.",
            reply_markup=main_menu_keyboard()
        )
        return MAIN_MENU

    text_out = f"✈️ *{origin} → {dest if dest != 'ANY' else 'Hər yer'} — Ucuz Biletlər:*\n\n"
    for f in flights[:10]:
        fdest = f.get("destination", "?")
        price = f.get("price", "?")
        fdate = f.get("depart_date", "?")
        airline = f.get("airline", "?")
        link = f"https://www.aviasales.com/search/{origin}{fdest}1"
        text_out += f"🏙 *{fdest}* — *{price} EUR*\n📅 {fdate} | ✈️ {airline}\n🔗 [Bilet al]({link})\n\n"

    await update.message.reply_text(text_out, parse_mode="Markdown", reply_markup=main_menu_keyboard(), disable_web_page_preview=True)
    return MAIN_MENU

# ─── BACKGROUND CHECKER ───────────────────────────────────────────────────────
async def check_alerts(app):
    """Hər 30 dəqiqədən bir bütün aktiv xəbərdarlıqları yoxla"""
    while True:
        await asyncio.sleep(CHECK_INTERVAL)
        logger.info("🔍 Xəbərdarlıqlar yoxlanılır...")
        db = get_db()
        alerts = db.execute(
            "SELECT id, user_id, origin, destination, max_price, currency, date_from, date_to, direct_only FROM alerts WHERE active=1"
        ).fetchall()
        db.close()

        for alert in alerts:
            aid, user_id, origin, destination, max_price, currency, date_from, date_to, direct_only = alert
            try:
                flights = await fetch_latest_prices(origin, destination, currency)
                for f in flights:
                    price = f.get("price", 9999)
                    if price <= max_price:
                        dest = f.get("destination", "?")
                        fdate = f.get("depart_date", "?")
                        airline = f.get("airline", "?")
                        flight_key = f"{aid}_{dest}_{fdate}_{price}"

                        db = get_db()
                        already_sent = db.execute(
                            "SELECT id FROM sent_alerts WHERE alert_id=? AND flight_key=?",
                            (aid, flight_key)
                        ).fetchone()

                        if not already_sent:
                            link = f"https://www.aviasales.com/search/{origin}{dest}1"
                            msg = (
                                f"🚨 *UCUZ BİLET TAPILDI!*\n\n"
                                f"✈️ *{origin} → {dest}*\n"
                                f"💰 *{price} {currency}* (limitiniz: {max_price} {currency})\n"
                                f"📅 Tarix: {fdate}\n"
                                f"🛫 Aviaşirkət: {airline}\n\n"
                                f"🔗 [Bilet al!]({link})\n\n"
                                f"⚡ Tez hərəkət edin, qiymətlər dəyişə bilər!"
                            )
                            try:
                                await app.bot.send_message(
                                    chat_id=user_id,
                                    text=msg,
                                    parse_mode="Markdown",
                                    disable_web_page_preview=True
                                )
                                db.execute(
                                    "INSERT INTO sent_alerts (alert_id, flight_key, sent_at) VALUES (?,?,?)",
                                    (aid, flight_key, datetime.now().isoformat())
                                )
                                db.commit()
                                logger.info(f"✅ Bildiriş göndərildi: {user_id} → {dest} {price} {currency}")
                            except Exception as e:
                                logger.error(f"Bildiriş xətası: {e}")
                        db.close()
            except Exception as e:
                logger.error(f"Alert {aid} yoxlama xətası: {e}")

# ─── MAIN ─────────────────────────────────────────────────────────────────────
def main():
    init_db()
    app = Application.builder().token(TELEGRAM_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[
            CommandHandler("start", start),
            CallbackQueryHandler(button_handler),
        ],
        states={
            MAIN_MENU: [CallbackQueryHandler(button_handler)],
            ADD_ALERT_ORIGIN: [MessageHandler(filters.TEXT & ~filters.COMMAND, alert_origin)],
            ADD_ALERT_DEST: [MessageHandler(filters.TEXT & ~filters.COMMAND, alert_dest)],
            ADD_ALERT_PRICE: [MessageHandler(filters.TEXT & ~filters.COMMAND, alert_price)],
            ADD_ALERT_CURRENCY: [CallbackQueryHandler(button_handler)],
            ADD_ALERT_DATE_FROM: [MessageHandler(filters.TEXT & ~filters.COMMAND, alert_date_from)],
            ADD_ALERT_DATE_TO: [MessageHandler(filters.TEXT & ~filters.COMMAND, alert_date_to)],
            ADD_ALERT_DIRECT: [CallbackQueryHandler(button_handler)],
            SEARCH_ORIGIN: [MessageHandler(filters.TEXT & ~filters.COMMAND, search_origin)],
            SEARCH_DEST: [MessageHandler(filters.TEXT & ~filters.COMMAND, search_dest)],
            SEARCH_DATE: [MessageHandler(filters.TEXT & ~filters.COMMAND, search_date)],
        },
        fallbacks=[
            CommandHandler("start", start),
            CallbackQueryHandler(button_handler, pattern="^back_main$"),
        ],
        allow_reentry=True,
    )

    app.add_handler(conv)

    # Arxa fonda xəbərdarlıq yoxlayıcısını işlət
    loop = asyncio.get_event_loop()
    loop.create_task(check_alerts(app))

    logger.info("🚀 Bot işə başladı!")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
