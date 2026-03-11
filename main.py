import logging
import random
from flask import Flask, render_template, request, session
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
import os
import json
from dotenv import load_dotenv
import threading
from datetime import datetime
import time
import asyncio
import os
import sys

# Определяем, запущены ли мы на Render
ON_RENDER = os.environ.get('RENDER', False)
PORT = int(os.environ.get('PORT', 5000))

load_dotenv()

# Настройка логирования
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# Flask приложение
app = Flask(__name__)
app.secret_key = os.urandom(24)

# ID админа
ADMIN_ID = "6673456311"

# Хранение данных
access_codes = {}  # {code: user_id}
used_codes = set()  # множество использованных кодов
user_attempts = {}  # {user_id: {'attempts': 0, 'total': 0, 'last_spin': None, 'spin_history': []}}
spin_history = []   # список вращений {user_id, prize, value, timestamp}
bot_instance = None  # для доступа к боту из Flask

# Призы на колесе - ТОЛЬКО 6 призов!
PRIZES = [
    {"id": 1, "name": "50 руб", "value": 50, "color": "#FF6B6B", "weight": 30},
    {"id": 2, "name": "100 руб", "value": 100, "color": "#4ECDC4", "weight": 25},
    {"id": 3, "name": "150 руб", "value": 150, "color": "#45B7D1", "weight": 20},
    {"id": 4, "name": "200 руб", "value": 200, "color": "#96CEB4", "weight": 15},
    {"id": 5, "name": "250 руб", "value": 250, "color": "#FFE194", "weight": 7},
    {"id": 6, "name": "300 руб", "value": 300, "color": "#D4A5A5", "weight": 3},
    {"id": 7, "name": "3000 руб", "value": 3000, "color": "#FFD700", "weight": 0},  # не выпадает
]

# Функция выбора приза с учетом весов
def select_prize():
    weights = [p["weight"] for p in PRIZES]
    return random.choices(PRIZES, weights=weights)[0]

@app.route('/')
def index():
    """Главная страница с колесом"""
    return render_template('wheel.html', prizes=PRIZES)

@app.route('/verify', methods=['POST'])
def verify():
    """Проверка кода доступа"""
    data = request.json
    code = data.get('code', '')
    user_id = data.get('user_id', '')
    
    print(f"Проверка кода: {code} для пользователя {user_id}")
    print(f"Активные коды: {access_codes}")
    
    # Проверяем код
    if code in access_codes:
        # Если код для "pending" - привязываем к пользователю
        if access_codes[code] == "pending":
            access_codes[code] = user_id
            print(f"Код {code} привязан к пользователю {user_id}")
        
        # Если код принадлежит этому пользователю
        if access_codes[code] == user_id:
            # Удаляем код из активных
            del access_codes[code]
            # Добавляем в использованные
            used_codes.add(code)
            
            session['verified'] = True
            session['user_id'] = user_id
            
            # Инициализируем пользователя если нет
            if user_id not in user_attempts:
                user_attempts[user_id] = {
                    'attempts': 0, 
                    'total': 0, 
                    'last_spin': None,
                    'spin_history': []
                }
            
            # Важно: Сбрасываем флаг has_spun для новой попытки
            # Теперь пользователь может крутить снова с новым кодом
            
            return {'success': True, 'message': 'Доступ разрешен', 'can_spin': True}
    
    return {'success': False, 'message': 'Неверный код'}

@app.route('/spin', methods=['POST'])
def spin():
    """Вращение колеса"""
    if not session.get('verified'):
        return {'success': False, 'message': 'Требуется авторизация'}
    
    user_id = session.get('user_id')
    
    # Проверяем, есть ли у пользователя активная сессия
    # Мы больше не проверяем has_spun, потому что новый код = новая попытка
    
    # Выбор случайного приза с весами
    prize = select_prize()
    
    # Сохраняем результат
    if user_id not in user_attempts:
        user_attempts[user_id] = {
            'attempts': 0, 
            'total': 0, 
            'last_spin': None,
            'spin_history': []
        }
    
    user_attempts[user_id]['attempts'] += 1
    user_attempts[user_id]['total'] += prize['value']
    user_attempts[user_id]['last_spin'] = {
        'prize': prize['name'],
        'value': prize['value'],
        'timestamp': datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    }
    user_attempts[user_id]['spin_history'].append(user_attempts[user_id]['last_spin'])
    
    # Сохраняем в общую историю
    spin_history.append({
        'user_id': user_id,
        'prize': prize['name'],
        'value': prize['value'],
        'timestamp': datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    })
    
    # Отправляем уведомление админу
    if bot_instance and user_id != ADMIN_ID:
        try:
            text = f"🎁 Новый выигрыш!\n"
            text += f"👤 User ID: {user_id}\n"
            text += f"🏆 Приз: {prize['name']}\n"
            text += f"💰 Сумма: {prize['value']} руб\n"
            text += f"📅 Всего выиграно: {user_attempts[user_id]['total']} руб\n"
            text += f"📅 Время: {datetime.now().strftime('%H:%M:%S')}"
            asyncio.run_coroutine_threadsafe(
                send_admin_notification(text),
                bot_instance.loop
            )
        except:
            pass
    
    # Очищаем сессию после вращения (чтобы нельзя было крутить дважды с одним кодом)
    session.clear()
    
    return {
        'success': True,
        'prize': prize,
        'total': user_attempts[user_id]['total'],
        'attempts': user_attempts[user_id]['attempts']
    }

async def send_admin_notification(text):
    """Отправка уведомления админу"""
    if bot_instance and ADMIN_ID:
        try:
            await bot_instance.bot.send_message(chat_id=ADMIN_ID, text=text)
        except:
            pass

# Telegram бот
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик команды /start"""
    user = update.effective_user
    user_id = str(user.id)
    
    # Если это админ - показываем КНОПКИ В ПОЛЕ ВВОДА
    if user_id == ADMIN_ID:
        # Создаем кнопки прямо в поле ввода сообщения
        keyboard = [
            ["🎟️ Выдать код"],
            ["📊 Статистика"]
        ]
        reply_markup = ReplyKeyboardMarkup(
            keyboard, 
            resize_keyboard=True,
            one_time_keyboard=False
        )
        
        await update.message.reply_text(
            "👑 Панель администратора\n\n"
            "Нажмите на кнопку в поле ввода сообщения:",
            reply_markup=reply_markup
        )
        return
    
    # Для обычных пользователей - кнопка Mini App и Мои призы
    web_app_url = "https://yee-couped-joy.ngrok-free.dev"  # ВАША ССЫЛКА
    
    # Создаем клавиатуру для пользователя
    keyboard = [
        ["🎰 Открыть колесо фортуны"],
        ["🎁 Мои призы"]
    ]
    reply_markup = ReplyKeyboardMarkup(
        keyboard,
        resize_keyboard=True,
        one_time_keyboard=False
    )
    
    # Проверяем, есть ли у пользователя история
    if user_id in user_attempts and user_attempts[user_id]['attempts'] > 0:
        total = user_attempts[user_id]['total']
        attempts = user_attempts[user_id]['attempts']
        
        message = (
            f"С возвращением, {user.first_name}!\n\n"
            f"🎰 Ваша статистика:\n"
            f"• Всего попыток: {attempts}\n"
            f"• Всего выиграно: {total} руб\n\n"
            f"У вас есть новый код от администратора?\n"
            f"Нажмите '🎰 Открыть колесо фортуны' чтобы войти.\n\n"
            f"Или нажмите '🎁 Мои призы' чтобы посмотреть историю."
        )
    else:
        message = (
            f"Привет, {user.first_name}!\n\n"
            f"🎰 Добро пожаловать в Колесо Фортуны!\n\n"
            f"У вас есть код от администратора?\n"
            f"Нажмите '🎰 Открыть колесо фортуны' чтобы войти.\n\n"
            f"Или нажмите '🎁 Мои призы' чтобы посмотреть свои выигрыши."
        )
    
    await update.message.reply_text(message, reply_markup=reply_markup)

async def handle_user_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка нажатий на кнопки пользователя"""
    user_id = str(update.effective_user.id)
    text = update.message.text
    
    # Если это админ - обрабатываем его кнопки
    if user_id == ADMIN_ID:
        if text == "🎟️ Выдать код":
            # Генерируем код для выдачи
            while True:
                code = str(random.randint(100000, 999999))
                if code not in used_codes and code not in access_codes:
                    break
            
            access_codes[code] = "pending"
            
            await update.message.reply_text(
                f"✅ Код сгенерирован: {code}\n\n"
                f"Отправьте этот код пользователю.\n"
                f"Код действителен до первого использования.\n\n"
                f"Новый код = новая попытка для пользователя!"
            )
            return
        
        elif text == "📊 Статистика":
            # Статистика
            total_users = len([u for u in user_attempts if u != ADMIN_ID])
            total_spins = sum(u['attempts'] for uid, u in user_attempts.items() if uid != ADMIN_ID)
            total_won = sum(u['total'] for uid, u in user_attempts.items() if uid != ADMIN_ID)
            
            # Статистика по призам
            prizes_count = {}
            for spin in spin_history:
                if spin['user_id'] != ADMIN_ID:
                    prize_name = spin['prize']
                    prizes_count[prize_name] = prizes_count.get(prize_name, 0) + 1
            
            # Топ игроков
            top_players = sorted(
                [(uid, data['total'], data['attempts']) for uid, data in user_attempts.items() if uid != ADMIN_ID],
                key=lambda x: x[1],
                reverse=True
            )[:5]
            
            stats_text = (
                f"📊 Статистика:\n\n"
                f"👥 Всего пользователей: {total_users}\n"
                f"🎡 Всего вращений: {total_spins}\n"
                f"💰 Выиграно всего: {total_won} руб\n"
                f"🎟️ Активных кодов: {len(access_codes)}\n"
                f"📝 Использовано кодов: {len(used_codes)}\n\n"
                f"🏆 Выигранные призы:\n"
            )
            
            if prizes_count:
                for prize_name, count in sorted(prizes_count.items(), key=lambda x: x[1], reverse=True):
                    stats_text += f"  • {prize_name}: {count} раз\n"
            else:
                stats_text += "  • Пока нет выигрышей\n"
            
            if top_players:
                stats_text += "\n👑 Топ игроков:\n"
                for i, (uid, total, attempts) in enumerate(top_players, 1):
                    stats_text += f"  {i}. {uid}: {total} руб ({attempts} попыток)\n"
            
            await update.message.reply_text(stats_text)
            return
    
    # Для обычных пользователей
    if text == "🎰 Открыть колесо фортуны":
        web_app_url = "https://yee-couped-joy.ngrok-free.dev"  # ВАША ССЫЛКА
        
        keyboard = [[InlineKeyboardButton(
            text="🎰 Открыть колесо",
            web_app={"url": web_app_url}
        )]]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await update.message.reply_text(
            "Нажмите кнопку ниже, чтобы открыть колесо:",
            reply_markup=reply_markup
        )
    
    elif text == "🎁 Мои призы":
        # Проверяем, есть ли у пользователя попытки
        if user_id not in user_attempts or user_attempts[user_id]['attempts'] == 0:
            # Нет попыток - предлагаем покрутить
            keyboard = [[InlineKeyboardButton(
                text="🎰 Открыть колесо",
                web_app={"url": "https://yee-couped-joy.ngrok-free.dev"}
            )]]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await update.message.reply_text(
                "😕 У вас пока нет выигрышей!\n\n"
                "Получите код у администратора и нажмите кнопку ниже, чтобы крутить колесо:",
                reply_markup=reply_markup
            )
        else:
            # Есть выигрыши - показываем
            total = user_attempts[user_id]['total']
            attempts = user_attempts[user_id]['attempts']
            
            message = f"🎁 Ваши призы:\n\n"
            message += f"💰 Всего выиграно: {total} руб\n"
            message += f"🎡 Всего попыток: {attempts}\n\n"
            
            if user_attempts[user_id]['spin_history']:
                message += "📜 История:\n"
                for spin in user_attempts[user_id]['spin_history'][-10:]:  # Последние 10
                    message += f"• {spin['prize']} - {spin['timestamp']}\n"
            else:
                message += "История выигрышей пуста"
            
            # Кнопка для новой попытки (если есть код)
            keyboard = [[InlineKeyboardButton(
                text="🎰 Открыть колесо",
                web_app={"url": "https://yee-couped-joy.ngrok-free.dev"}
            )]]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await update.message.reply_text(
                message,
                reply_markup=reply_markup
            )

async def res_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Скрытая команда /res для сброса"""
    user_id = str(update.effective_user.id)
    
    if user_id != ADMIN_ID:
        await update.message.reply_text("⛔ У вас нет прав")
        return
    
    # Сброс всех данных
    access_codes.clear()
    used_codes.clear()
    user_attempts.clear()
    spin_history.clear()
    
    await update.message.reply_text(
        "✅ Бот полностью сброшен!\n"
        "Все коды и история удалены."
    )

def run_flask():
    """Запуск Flask приложения"""
    if ON_RENDER:
        # На Render используем gunicorn
        return
    else:
        # Локально запускаем обычный Flask
        app.run(host='0.0.0.0', port=PORT, debug=False, use_reloader=False)

def main():
    """Запуск бота"""
    global bot_instance
    
    # Токен бота
    token = os.getenv('BOT_TOKEN')
    if not token or token == 'YOUR_BOT_TOKEN_HERE':
        print("ОШИБКА: Не указан токен бота!")
        return
    
    # Создание приложения
    application = Application.builder().token(token).build()
    bot_instance = application
    
    # Добавление обработчиков
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("res", res_command))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_user_buttons))
    
    # Запуск Flask в отдельном потоке
    flask_thread = threading.Thread(target=run_flask)
    flask_thread.daemon = True
    flask_thread.start()
    
    print("✅ Бот запущен!")
    print(f"📱 Токен: {token[:10]}...")
    print(f"👑 Admin ID: {ADMIN_ID}")
    print("🚀 Flask сервер запущен на http://localhost:5000")
    print("\n🔧 Инструкция:")
    print("👑 Админ:")
    print("  • /start - кнопки 'Выдать код' и 'Статистика'")
    print("  • /res - скрытый сброс")
    print("\n👤 Пользователи:")
    print("  • /start - кнопки 'Открыть колесо' и 'Мои призы'")
    print("  • Новый код = новая попытка")
    print("  • Вся история сохраняется")
    
    # Запуск бота
    application.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == '__main__':
    main()