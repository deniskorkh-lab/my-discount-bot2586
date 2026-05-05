import asyncio
import json
import sqlite3
import re
from datetime import datetime
from typing import Dict, List, Optional

import aiohttp
import requests
from bs4 import BeautifulSoup
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

# ========== КОНФИГУРАЦИЯ ==========
BOT_TOKEN = "ТВОЙ_ТОКЕН_ОТ_BOTFATHER"
OZON_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
    'Accept-Language': 'ru-RU,ru;q=0.9',
}
WB_API_URL = "https://card.wb.ru/cards/v2/detail"  # Официальное API WB

# ========== БАЗА ДАННЫХ ==========
def init_db():
    conn = sqlite3.connect('discounts.db')
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS users 
                 (user_id INTEGER PRIMARY KEY, min_discount INTEGER, category TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS sent_products 
                 (product_id TEXT PRIMARY KEY, sent_at TIMESTAMP)''')
    conn.commit()
    conn.close()

def add_user(user_id, min_discount=50, category='all'):
    conn = sqlite3.connect('discounts.db')
    c = conn.cursor()
    c.execute('INSERT OR REPLACE INTO users (user_id, min_discount, category) VALUES (?, ?, ?)',
              (user_id, min_discount, category))
    conn.commit()
    conn.close()

def get_user_settings(user_id):
    conn = sqlite3.connect('discounts.db')
    c = conn.cursor()
    c.execute('SELECT min_discount, category FROM users WHERE user_id = ?', (user_id,))
    row = c.fetchone()
    conn.close()
    return row if row else (50, 'all')

def is_product_sent(product_id):
    conn = sqlite3.connect('discounts.db')
    c = conn.cursor()
    c.execute('SELECT 1 FROM sent_products WHERE product_id = ?', (product_id,))
    exists = c.fetchone() is not None
    conn.close()
    return exists

def mark_product_sent(product_id):
    conn = sqlite3.connect('discounts.db')
    c = conn.cursor()
    c.execute('INSERT INTO sent_products (product_id, sent_at) VALUES (?, ?)',
              (product_id, datetime.now()))
    conn.commit()
    conn.close()

# ========== ПАРСИНГ OZON ==========
async def parse_ozon_discounts(search_query: str = "всё", limit: int = 20) -> List[Dict]:
    """Парсит товары со скидками на Ozon через поиск"""
    url = "https://www.ozon.ru/search/"
    params = {
        'text': search_query,
        'sorting': 'discount',  # сортировка по скидке
        'page': 1
    }
    
    async with aiohttp.ClientSession(headers=OZON_HEADERS) as session:
        async with session.get(url, params=params) as response:
            html = await response.text()
    
    soup = BeautifulSoup(html, 'html.parser')
    products = []
    
    # Ищем карточки товаров (селекторы могут меняться, обновить под актуальные)
    for card in soup.select('[data-testid="grid-cell"]')[:limit]:
        try:
            # Название
            title_elem = card.select_one('span.tsBody500Medium')
            title = title_elem.text.strip() if title_elem else "Без названия"
            
            # Цены
            price_old_elem = card.select_one('span.tsHeadline400Regular')
            price_current_elem = card.select_one('span.tsHeadline500Medium')
            
            price_old = extract_price(price_old_elem.text if price_old_elem else "")
            price_current = extract_price(price_current_elem.text if price_current_elem else "")
            
            if price_old and price_current and price_old > price_current:
                discount = int((price_old - price_current) / price_old * 100)
                
                # Ссылка
                link_elem = card.select_one('a')
                link = "https://www.ozon.ru" + link_elem['href'] if link_elem else ""
                
                # Фото
                img_elem = card.select_one('img')
                img_url = img_elem.get('src') or img_elem.get('data-src') if img_elem else ""
                
                products.append({
                    'platform': 'Ozon',
                    'title': title,
                    'price_old': price_old,
                    'price_current': price_current,
                    'discount': discount,
                    'link': link,
                    'image': img_url
                })
        except Exception as e:
            print(f"Ozon parsing error: {e}")
            continue
    
    return products

# ========== ПАРСИНГ WILDBERRIES ==========
async def parse_wb_discounts(search_query: str = "", limit: int = 20) -> List[Dict]:
    """Парсинг WB через их официальное API"""
    # Поиск товаров по запросу
    search_url = "https://search.wb.ru/exactmatch/ru/common/v4/search"
    params = {
        'query': search_query if search_query else "все",
        'sort': 'popular',
        'page': 1,
        'limit': limit
    }
    
    async with aiohttp.ClientSession() as session:
        async with session.get(search_url, params=params) as response:
            data = await response.json()
    
    products = []
    for product in data.get('data', {}).get('products', []):
        try:
            original_price = product.get('priceU', 0) / 100
            sale_price = product.get('salePriceU', 0) / 100
            
            if original_price > sale_price and sale_price > 0:
                discount = int((original_price - sale_price) / original_price * 100)
                
                # Формируем ссылку
                product_id = product.get('id')
                link = f"https://www.wildberries.ru/catalog/{product_id}/detail.aspx"
                
                # Фото
                photo_id = product.get('photo')
                img_url = f"https://images.wbstatic.net/c246x328/{photo_id}.jpg" if photo_id else ""
                
                products.append({
                    'platform': 'Wildberries',
                    'title': product.get('name', 'Без названия'),
                    'price_old': int(original_price),
                    'price_current': int(sale_price),
                    'discount': discount,
                    'link': link,
                    'image': img_url
                })
        except Exception as e:
            print(f"WB parsing error: {e}")
            continue
    
    # Сортируем по максимальной скидке
    products.sort(key=lambda x: x['discount'], reverse=True)
    return products[:limit]

def extract_price(text: str) -> Optional[int]:
    """Извлекает число из строки цены (удаляет пробелы, ₽ и т.д.)"""
    numbers = re.findall(r'\d+', text.replace(' ', ''))
    return int(''.join(numbers)) if numbers else None

# ========== ФОРМАТИРОВАНИЕ СООБЩЕНИЯ ==========
def format_product_message(product: Dict) -> str:
    discount_emoji = "🔥" if product['discount'] >= 70 else "💰" if product['discount'] >= 50 else ""
    return (f"{discount_emoji} *{product['platform']}*\n\n"
            f"📦 {product['title'][:80]}\n\n"
            f"💸 Было: ~~{product['price_old']}₽~~\n"
            f"✅ Стало: *{product['price_current']}₽*\n"
            f"🎯 Скидка: *-{product['discount']}%*\n\n"
            f"[🔗 Открыть в приложении]({product['link']})")

# ========== ТЕЛЕГРАМ КОМАНДЫ ==========
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    add_user(user_id)
    
    keyboard = [
        [InlineKeyboardButton("🔍 Найти лучшие скидки сейчас", callback_data="find_deals")],
        [InlineKeyboardButton("⚙️ Настройки фильтров", callback_data="settings")],
        [InlineKeyboardButton("📊 Топ 10 скидок за сегодня", callback_data="top_today")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_text(
        "🛍️ *Бот для поиска товаров с максимальными скидками на Ozon и Wildberries*\n\n"
        "Я найду для тебя самые выгодные предложения с реальными скидками до 50-90%\n\n"
        "Нажми на кнопку ниже, чтобы начать:",
        parse_mode="Markdown",
        reply_markup=reply_markup
    )

async def find_deals(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    user_id = query.from_user.id
    min_discount, category = get_user_settings(user_id)
    
    await query.edit_message_text("🔍 Ищу товары с максимальными скидками... Подожди 5-10 секунд")
    
    # Парсим обе платформы
    ozon_deals = await parse_ozon_discounts(category, limit=10)
    wb_deals = await parse_wb_discounts(category, limit=10)
    
    all_deals = ozon_deals + wb_deals
    # Фильтруем по минимальной скидке
    filtered = [d for d in all_deals if d['discount'] >= min_discount]
    filtered.sort(key=lambda x: x['discount'], reverse=True)
    
    if not filtered:
        await query.edit_message_text(
            f"😕 Не нашёл товаров со скидкой ≥{min_discount}% в категории '{category}'.\n"
            "Попробуй изменить настройки (команда /settings) или перезапусти поиск через пару минут."
        )
        return
    
    # Отправляем топ-5
    await query.delete_message()  # удаляем сообщение "ищу"
    for product in filtered[:5]:
        caption = format_product_message(product)
        if product['image']:
            try:
                await context.bot.send_photo(
                    chat_id=query.message.chat_id,
                    photo=product['image'],
                    caption=caption,
                    parse_mode="Markdown"
                )
            except:
                await context.bot.send_message(
                    chat_id=query.message.chat_id,
                    text=caption,
                    parse_mode="Markdown"
                )
        else:
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=caption,
                parse_mode="Markdown"
            )
        # Отмечаем отправленным, чтобы не дублировать
        mark_product_sent(product['link'])
    
    await context.bot.send_message(
        query.message.chat_id,
        "✅ Это самые горячие предложения сейчас!\n"
        "Нажми /find_deals снова через пару часов — скидки обновляются часто."
    )

async def settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    keyboard = [
        [InlineKeyboardButton("🎯 Мин. скидка 30%", callback_data="set_discount_30"),
         InlineKeyboardButton("🎯 Мин. скидка 50%", callback_data="set_discount_50")],
        [InlineKeyboardButton("🎯 Мин. скидка 70%", callback_data="set_discount_70")],
        [InlineKeyboardButton("📂 Категория: Электроника", callback_data="set_cat_electronics"),
         InlineKeyboardButton("👕 Категория: Одежда", callback_data="set_cat_clothing")],
        [InlineKeyboardButton("🏠 Категория: Дом", callback_data="set_cat_home")],
        [InlineKeyboardButton("🔄 Сбросить все настройки", callback_data="reset_settings")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    user_id = query.from_user.id
    min_discount, category = get_user_settings(user_id)
    await query.edit_message_text(
        f"⚙️ *Текущие настройки:*\n"
        f"• Минимальная скидка: *{min_discount}%*\n"
        f"• Категория: *{category}*\n\n"
        f"Выбери новые значения:",
        parse_mode="Markdown",
        reply_markup=reply_markup
    )

async def handle_settings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    
    data = query.data
    current_discount, current_cat = get_user_settings(user_id)
    
    if data.startswith("set_discount_"):
        discount = int(data.split("_")[-1])
        add_user(user_id, discount, current_cat)
        await query.edit_message_text(f"✅ Минимальная скидка установлена на {discount}%")
    elif data.startswith("set_cat_"):
        category_map = {
            "electronics": "электроника",
            "clothing": "одежда",
            "home": "дом"
        }
        cat = category_map.get(data.split("_")[-1], "всё")
        add_user(user_id, current_discount, cat)
        await query.edit_message_text(f"✅ Категория изменена на '{cat}'")
    elif data == "reset_settings":
        add_user(user_id, 50, 'all')
        await query.edit_message_text("✅ Настройки сброшены: скидка 50%, категория 'все'")
    
    # Возвращаем в главное меню через 2 секунды
    await asyncio.sleep(2)
    keyboard = [[InlineKeyboardButton("🔍 Найти лучшие скидки сейчас", callback_data="find_deals")]]
    await query.edit_message_text(
        "Возвращаюсь в главное меню...",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

def main():
    init_db()
    app = Application.builder().token(8748548161:AAHqDXldTZ3KCePXx6DHG5bTPHlm2x7L9i4).build()
    
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("find_deals", find_deals))
    app.add_handler(CallbackQueryHandler(find_deals, pattern="^find_deals$"))
    app.add_handler(CallbackQueryHandler(settings, pattern="^settings$"))
    app.add_handler(CallbackQueryHandler(handle_settings_callback, pattern="^(set_discount_|set_cat_|reset_settings)"))
    
    print("Бот запущен...")
    app.run_polling()

if __name__ == "__main__":
    main()
