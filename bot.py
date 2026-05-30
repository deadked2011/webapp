import asyncio
import html
import io  # Добавлено для работы с буфером памяти при конвертации фото
import json
import logging
import aiosqlite
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter  # Импорт TelegramRetryAfter для флуд-контроля
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton,
    BufferedInputFile,
    WebAppInfo,
)

# Избегаем ModuleNotFoundError на старых версиях aiogram
try:
    from aiogram.client.session.middlewares.retry import RetryRequestMiddleware  # Исправлено: добавлен 's'
except ModuleNotFoundError:
    try:
        from aiogram.client.session.middleware.retry import RetryRequestMiddleware
    except ModuleNotFoundError:
        RetryRequestMiddleware = None

# ─── НАСТРОЙКИ И КОНСТАНТЫ ──────────────────────────────────────────────────
TOKEN = "8666458548:AAEBXODynfHAY5BM-mqT80P7o7ILAcpL07c"
ADMIN_CHAT_ID = -1003538796305 
SECRET_API_TOKEN = "MySuperSecretPassword123" # Пароль для защиты от взлома
WEBAPP_URL = "https://ВАШ_ДОМЕН.onrender.com/courier"  # ← замени после деплоя
SITE_ORDER_MANAGER_ID = 0 # Чтобы избавиться от "магического нуля" в коде
DB_PATH = "delivery.db"

bot = Bot(token=TOKEN)
dp = Dispatcher(storage=MemoryStorage())
logging.basicConfig(level=logging.INFO)

# ─── АСИНХРОННАЯ БАЗА ДАННЫХ (Улучшено) ─────────────────────────────────────

async def init_db():
    """Создает таблицы при старте"""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT, 
            text TEXT, 
            manager_id INTEGER, 
            manager_name TEXT,
            courier_id INTEGER, 
            courier_name TEXT, 
            status TEXT DEFAULT 'free',
            payment TEXT, 
            comment TEXT, 
            chat_id INTEGER, 
            message_id INTEGER,
            receipt_photo_id TEXT
        )
        """)
        await db.commit()

async def exec_db(query: str, params: tuple = ()) -> tuple:
    """Универсальная функция для записи в БД (без дублирования кода)"""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(query, params) as cursor:
            await db.commit()
            return cursor.lastrowid, cursor.rowcount

async def q(oid: int) -> dict:
    """Асинхронное получение заказа"""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM orders WHERE id=?", (oid,)) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

# ─── МАШИНА СОСТОЯНИЙ ───────────────────────────────────────────────────────
class S(StatesGroup):
    cash_comment = State()
    edit_order_text = State()
    card_receipt = State()          # Добавлено состояние ожидания чека по карте
    force_close_comment = State()   # Добавлено состояние для закрытия без чека

# ─── ФОРМАТИРОВАНИЕ ────────────────────────────────────────────────────────
def fmt(o: dict, override_status: str = None, note: str = None) -> str:
    text_s = html.escape(o["text"] or "")
    
    m_name = (o['manager_name'] or 'Менеджер').split()[0]
    m_name_clean = "".join(c for c in m_name if c.isalnum() or c == "_") or m_name
    info = [f"👤 #{html.escape(m_name_clean)}"]
    
    if o["courier_id"]:
        c_name = (o['courier_name'] or 'Курьер').split()[0]
        c_name_clean = "".join(c for c in c_name if c.isalnum() or c == "_") or c_name
        info.append(f"🚗 #{html.escape(c_name_clean)}")

    if override_status:
        info.append(override_status)
    elif o["status"] != "closed": 
        if o["status"] == "wait_manager":
            info.append("#Подтверждение")
        else:
            st_map = {"free": "Свободен", "delivery": "В пути"}
            info.append(st_map.get(o["status"], o["status"]))

    if o["payment"]:
        info.append(f"💰 {html.escape(o['payment'])}")

    res = f"{text_s}\n" + " | ".join(info)

    if o["comment"] and o["comment"] not in ["Без комментария", ""]:
        res += f"\n\n💬 {html.escape(o['comment'])}"

    if note:
        res += f"\n\n<i>{note}</i>"
    return res

async def edit_msg(o: dict, text: str, kb: InlineKeyboardMarkup = None, call: types.CallbackQuery = None):
    """Универсальное редактирование: умеет править и text, и подписи к файлам с логированием скрытых ошибок"""
    try:
        await bot.edit_message_text(
            chat_id=o["chat_id"], 
            message_id=o["message_id"],
            text=text, 
            reply_markup=kb, 
            parse_mode="HTML"
        )
    except TelegramRetryAfter as e:
        # Логируем в консоль и отправляем всплывающее окно пользователю в Telegram
        print(f"⚠️ [Flood Control] Превышен лимит запросов! Автоматически ожидаем {e.retry_after} сек. перед повторным обновлением карточки №{o.get('id')}...")
        if call:
            try:
                await call.answer(
                    f"⚠️ Лимит запросов превышен! Бот перегружен.\nПожалуйста, подождите {e.retry_after} сек., карточка обновится сама.", 
                    show_alert=True
                )
            except Exception:
                pass
        await asyncio.sleep(e.retry_after)
        await edit_msg(o, text, kb, call=call)
    except TelegramBadRequest as e:
        if "message can't be edited" in str(e) or "there is no text" in str(e):
            try:
                await bot.edit_message_caption(
                    chat_id=o["chat_id"],
                    message_id=o["message_id"],
                    caption=text,
                    reply_markup=kb,
                    parse_mode="HTML"
                )
            except TelegramRetryAfter as ex:
                # Повторяем логику алерта для медиа-сообщений (с файлом чека)
                print(f"⚠️ [Flood Control] Превышен лимит запросов для медиа-карточки! Автоматически ожидаем {ex.retry_after} сек...")
                if call:
                    try:
                        await call.answer(
                            f"⚠️ Лимит запросов превышен! Бот перегружен.\nПожалуйста, подождите {ex.retry_after} сек., карточка обновится сама.", 
                            show_alert=True
                        )
                    except Exception:
                        pass
                await asyncio.sleep(ex.retry_after)
                await edit_msg(o, text, kb, call=call)
            except TelegramBadRequest as e_cap:
                print(f"❌ [TelegramBadRequest Caption] Ошибка при изменении медиа-карточки №{o.get('id')}: {e_cap}")
        else:
            # Выводим в консоль, если карточка не обновилась по другой причине (например, сообщение удалено или не изменено)
            print(f"❌ [TelegramBadRequest Text] Не удалось обновить текст карточки №{o.get('id')}. Ошибка: {e}")

# ─── КЛАВИАТУРЫ ─────────────────────────────────────────────────────────────
def kb_initial(oid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📦 Доставлено", callback_data=f"done_{oid}"),
        InlineKeyboardButton(text="⚙️ Опции", callback_data=f"options_{oid}")
    ]])

def kb_options(oid: int, has_courier: bool = False) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text="✏️ Текст", callback_data=f"edit_txt_{oid}")],
        [InlineKeyboardButton(text="🗑 Удалить", callback_data=f"cancel_confirm_{oid}")]
    ]
    if has_courier:
        buttons.insert(0, [InlineKeyboardButton(text="🔄 Вернуть в работу", callback_data=f"release_{oid}")])
    
    buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data=f"back_to_main_{oid}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

# ─── ВСПОМОГАТЕЛЬНЫЙ АВТОСБРОС ЗАВИСШИХ СОСТОЯНИЙ ───────────────────────────
async def reset_prev_state(call: types.CallbackQuery, state: FSMContext):
    """Удаляет старые сообщения-подсказки бота и возвращает брошенную карточку в исходный вид"""
    current_state = await state.get_state()
    if current_state:
        data = await state.get_data()
        prev_oid = data.get("oid")
        p_id = data.get("p_id")
        
        if p_id:
            try:
                await bot.delete_message(chat_id=call.message.chat.id, message_id=p_id)
            except TelegramBadRequest:
                pass
        
        if prev_oid:
            prev_o = await q(prev_oid)
            if prev_o and prev_o["status"] not in ["closed", "wait_manager"]:
                await edit_msg(prev_o, fmt(prev_o), kb_initial(prev_oid), call=call)
                
        await state.clear()

# ─── ОБРАБОТЧИК ДЛЯ БРАУЗЕРА (С защитой) ───────────────────────────────────

async def handle_ext_order(request):
    if request.method == "OPTIONS":
        return web.Response(status=200, headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
        })

    try:
        data = await request.json()
        incoming_key = data.get("secret_key")
        
        if incoming_key != SECRET_API_TOKEN:
            print(f"DEBUG: Ошибка! Получен ключ: {incoming_key}")
            return web.Response(status=403, text="Неверный пароль")

        order_text = data.get("text", "Без текста")
        
        last_id, _ = await exec_db(
            "INSERT INTO orders (text, manager_id, manager_name, chat_id, status) VALUES (?, ?, ?, ?, ?)", 
            (order_text, SITE_ORDER_MANAGER_ID, "Сайт", ADMIN_CHAT_ID, "free")
        )
        oid = last_id
        o = await q(oid)
        sent = await bot.send_message(chat_id=ADMIN_CHAT_ID, text=fmt(o), reply_markup=kb_initial(oid), parse_mode="HTML")
        await exec_db("UPDATE orders SET chat_id=?, message_id=? WHERE id=?", (sent.chat.id, sent.message_id, oid))
        
        print(f"DEBUG: Заказ №{oid} успешно создан!")
        return web.Response(text="OK", status=200, headers={"Access-Control-Allow-Origin": "*"})
        
    except Exception as e:
        print(f"DEBUG: Ошибка API: {e}")
        return web.Response(text="Error", status=500, headers={"Access-Control-Allow-Origin": "*"})

# ─── ОБРАБОТЧИКИ ────────────────────────────────────────────────────────────

@dp.message(F.text.startswith("!!"))
@dp.edited_message(F.text.startswith("!!"))
async def create_order(message: types.Message):
    content = message.text[2:].strip()
    if not content: return
    
    last_id, _ = await exec_db(
        "INSERT INTO orders (text, manager_id, manager_name) VALUES (?, ?, ?)", 
        (content, message.from_user.id, message.from_user.full_name)
    )
    oid = last_id
    
    try: await message.delete()
    except TelegramBadRequest: pass
    
    o = await q(oid)
    sent = await message.answer(fmt(o), reply_markup=kb_initial(oid), parse_mode="HTML")
    
    await exec_db("UPDATE orders SET chat_id=?, message_id=? WHERE id=?", (sent.chat.id, sent.message_id, oid))

@dp.callback_query(F.data.startswith("done_"))
async def done_menu(call: types.CallbackQuery, state: FSMContext):
    await reset_prev_state(call, state)
    
    oid = int(call.data.split("_")[1])
    o = await q(oid)
    
    if o["courier_id"] and o["courier_id"] != call.from_user.id:
        return await call.answer("❌ Заказ уже занят другим курьером!", show_alert=True)
    
    if not o["courier_id"]:
        _, rowcount = await exec_db(
            "UPDATE orders SET courier_id=?, courier_name=?, status='delivery' WHERE id=? AND courier_id IS NULL",
            (call.from_user.id, call.from_user.full_name, oid)
        )
        if rowcount == 0:
            return await call.answer("❌ Заказ уже перехватил другой курьер!", show_alert=True)
        o = await q(oid)
    
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💵 Нал", callback_data=f"pre_cash_{oid}"), 
         InlineKeyboardButton(text="💳 Карта", callback_data=f"pre_card_{oid}")],
        [InlineKeyboardButton(text="✅ Оплачен", callback_data=f"pre_paid_{oid}"),
         InlineKeyboardButton(text="◀️ Назад (Вернуть)", callback_data=f"release_{oid}")]
    ])
    await edit_msg(o, fmt(o, override_status="💳 Оплата"), kb, call=call)

@dp.callback_query(F.data.startswith("release_"))
async def release_order(call: types.CallbackQuery, state: FSMContext):
    await reset_prev_state(call, state)
    oid = int(call.data.split("_")[1])
    o = await q(oid)
    
    if o.get("payment"):
        return await call.answer("❌ Нельзя вернуть заказ! По нему уже внесена информация об оплате.", show_alert=True)
        
    await exec_db("UPDATE orders SET courier_id=NULL, courier_name=NULL, status='free', payment=NULL, comment=NULL, receipt_photo_id=NULL WHERE id=?", (oid,))
    o = await q(oid)
    await call.answer("Заказ снова свободен для всех!")
    await edit_msg(o, fmt(o), kb_initial(oid), call=call)

@dp.callback_query(F.data.startswith("options_"))
async def show_options(call: types.CallbackQuery, state: FSMContext):
    await reset_prev_state(call, state)
    
    oid = int(call.data.split("_")[1])
    o = await q(oid)
    
    is_mgr = o["manager_id"] == call.from_user.id
    is_cur = o["courier_id"] == call.from_user.id
    is_site_order = o["manager_id"] == SITE_ORDER_MANAGER_ID

    if not is_mgr and not is_cur and not is_site_order:
        return await call.answer("❌ Управлять заказом может только автор или курьер!", show_alert=True)
        
    if is_site_order and not is_cur:
        await exec_db("UPDATE orders SET manager_id=?, manager_name=? WHERE id=?", (call.from_user.id, call.from_user.full_name, oid))
        o = await q(oid)
        
    await edit_msg(o, fmt(o, note="Настройки:"), kb_options(oid, has_courier=bool(o["courier_id"])), call=call)

@dp.callback_query(F.data.startswith("pre_"))
async def pre_confirm(call: types.CallbackQuery):
    _, p_type, oid = call.data.split("_")
    oid = int(oid)
    o = await q(oid)
    if o["courier_id"] != call.from_user.id: 
        return await call.answer("❌ Не твой заказ!", show_alert=True)
    payment_labels = {"cash": "Наличные", "card": "Карта", "paid": "Оплачено"}
    label = payment_labels[p_type]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"✅ Да, {label}", callback_data=f"confirm_{p_type}_{oid}")],
        [InlineKeyboardButton(text="❌ Назад", callback_data=f"done_{oid}")]
    ])
    await edit_msg(o, fmt(o, override_status=f"❓ {label}?"), kb, call=call)

@dp.callback_query(F.data.startswith("confirm_"))
async def final_confirm(call: types.CallbackQuery, state: FSMContext):
    _, p_type, oid = call.data.split("_")
    oid = int(oid)
    o = await q(oid)
    if o["courier_id"] != call.from_user.id: 
        return await call.answer("❌ Не твой заказ!", show_alert=True)
        
    if p_type == "cash":
        await state.set_state(S.cash_comment)
        await state.update_data(oid=oid)
        
        inline_cash_kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Без комментария", callback_data=f"skip_comment_{oid}")]
        ])
        p = await bot.send_message(
            chat_id=call.message.chat.id,
            text=f"⌨️ [Заказ №{oid}] Напишите комментарий к наличным или нажмите кнопку ниже:",
            reply_to_message_id=call.message.message_id,
            reply_markup=inline_cash_kb
        )
        await state.update_data(p_id=p.message_id)
        await edit_msg(o, fmt(o, override_status="🕐 Жду коммент"), call=call)
        
    elif p_type == "card":
        await state.set_state(S.card_receipt)
        await state.update_data(oid=oid)
        
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚫 Не могу прикрепить чек", callback_data=f"force_card_close_{oid}")]
        ])
        await edit_msg(
            o, 
            fmt(o, override_status="🕐 Жду файл чека", note="📸 Отправьте чек (фотографией или файлом) прямо в чат:"), 
            kb,
            call=call
        )
        await state.update_data(p_id=None)
        
    else:
        payment_val = "Оплачено"
        await exec_db("UPDATE orders SET payment=?, status='closed' WHERE id=?", (payment_val, oid))
        o = await q(oid)
        await edit_msg(o, fmt(o), call=call)

@dp.callback_query(F.data.startswith("skip_comment_"))
async def skip_cash_comment(call: types.CallbackQuery, state: FSMContext):
    oid = int(call.data.split("_")[-1])
    o = await q(oid)
    if not o or o["courier_id"] != call.from_user.id: 
        return await call.answer("❌ Не твой заказ!", show_alert=True)
        
    await exec_db("UPDATE orders SET payment='Наличные', status='wait_manager', comment='Без комментария' WHERE id=?", (oid,))
    
    try: 
        await call.message.delete()
    except TelegramBadRequest: 
        pass
        
    await state.clear()
    
    o = await q(oid)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="💰 Менеджер, подтверди!", callback_data=f"mgr_confirm_{oid}")]])
    await edit_msg(o, fmt(o), kb, call=call)
    await call.answer()

@dp.message(S.cash_comment)
async def cash_comment_input(message: types.Message, state: FSMContext):
    if not message.text:
        return await message.answer("❌ Пожалуйста, отправьте комментарий текстом.")
        
    data = await state.get_data()
    oid = data.get("oid")
    o = await q(oid)
    if o["courier_id"] != message.from_user.id: return
    
    comment = message.text
    await exec_db("UPDATE orders SET payment='Наличные', status='wait_manager', comment=? WHERE id=?", (comment, oid))
    
    try: 
        await message.delete()
        if data.get('p_id'):
            await bot.delete_message(message.chat.id, data['p_id'])
    except TelegramBadRequest: pass
    await state.clear()
    
    o = await q(oid)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="💰 Менеджер, подтверди!", callback_data=f"mgr_confirm_{oid}")]])
    await edit_msg(o, fmt(o), kb)

# ─── БЛОК ОБРАБОТКИ ЧЕКА (ПРИНУДИТЕЛЬНАЯ КОНВЕРТАЦИЯ В ДОКУМЕНТ) ───────────

@dp.message(S.card_receipt, F.photo | F.document)
async def card_receipt_input(message: types.Message, state: FSMContext):
    data = await state.get_data()
    oid = data.get("oid")
    o = await q(oid)
    if o["courier_id"] != message.from_user.id: 
        return await state.clear()
        
    try:
        o["status"] = "closed"
        o["payment"] = "Карта"
        
        if message.document:
            file_id = message.document.file_id
            sent = await bot.send_document(
                chat_id=o["chat_id"],
                document=file_id,
                caption=fmt(o),
                parse_mode="HTML"
            )
        else:
            photo_file_id = message.photo[-1].file_id
            file_buffer = await bot.download(photo_file_id)
            
            document_file = BufferedInputFile(
                file_buffer.getvalue(), 
                filename="чек.jpg"
            )
            
            sent = await bot.send_document(
                chat_id=o["chat_id"],
                document=document_file,
                caption=fmt(o),
                parse_mode="HTML"
            )
            file_id = sent.document.file_id
            
        await exec_db("UPDATE orders SET payment='Карта', status='closed', receipt_photo_id=?, message_id=? WHERE id=?", (file_id, sent.message_id, oid))
        
        try: 
            await bot.delete_message(chat_id=o["chat_id"], message_id=o["message_id"])
        except TelegramBadRequest: 
            pass

        try: 
            await message.delete()
            if data.get('p_id'):
                await bot.delete_message(message.chat.id, data['p_id'])
        except TelegramBadRequest: 
            pass
            
        await state.clear()

    except Exception as e:
        logging.error(f"Ошибка конвертации и отправки чека: {e}")
        await message.answer("❌ Произошла ошибка при сохранении чека. Старая карточка сохранена, попробуйте еще раз.")

@dp.message(S.card_receipt)
async def card_receipt_invalid(message: types.Message, state: FSMContext):
    try: await message.delete()
    except TelegramBadRequest: pass
    
    warn = await message.answer(
        "⚠️ <b>ВНИМАНИЕ!</b> Нужно отправить именно <b>файл или фотографию</b> чека.\n"
        "Если не получается, нажмите кнопку «🚫 Не могу прикрепить чек» выше."
    )
    await asyncio.sleep(4)
    try: await warn.delete()
    except TelegramBadRequest: pass

# ─── ОБРАБОТКА ПРИНУДИТЕЛЬНОГО ЗАКРЫТИЯ БЕЗ ЧЕКА ───────────────────────────

@dp.callback_query(F.data.startswith("force_card_close_"))
async def force_card_close_start(call: types.CallbackQuery, state: FSMContext):
    oid = int(call.data.split("_")[-1])
    o = await q(oid)
    if o["courier_id"] != call.from_user.id:
        return await call.answer("❌ Не твой заказ!", show_alert=True)
        
    await state.set_state(S.force_close_comment)
    await state.update_data(oid=oid)
    
    p = await bot.send_message(
        chat_id=call.message.chat.id,
        text=f"⌨️ [Заказ №{oid}] Напишите комментарий (причину), почему закрываете заказ без чека:",
        reply_to_message_id=call.message.message_id
    )
    await state.update_data(p_id=p.message_id)
    await edit_msg(o, fmt(o, override_status="🕐 Жду причину закрытия"), call=call)
    await call.answer()

@dp.message(S.force_close_comment)
async def force_card_close_input(message: types.Message, state: FSMContext):
    if not message.text:
        return await message.answer("❌ Пожалуйста, напишите цену текстом.")
        
    data = await state.get_data()
    oid = data.get("oid")
    o = await q(oid)
    if o["courier_id"] != message.from_user.id: return
    
    comment = f"Без чека: {message.text}"
    await exec_db("UPDATE orders SET payment='Карта', status='closed', comment=? WHERE id=?", (comment, oid))
    
    try: 
        await message.delete()
        if data.get('p_id'):
            await bot.delete_message(message.chat.id, data['p_id'])
    except TelegramBadRequest: pass
    await state.clear()
    
    o = await q(oid)
    await edit_msg(o, fmt(o))

# ─── ОСТАЛЬНЫЕ ОБРАБОТЧИКИ ──────────────────────────────────────────────────

@dp.callback_query(F.data.startswith("mgr_confirm_"))
async def mgr_final(call: types.CallbackQuery):
    oid = int(call.data.split("_")[2])
    o = await q(oid)
    
    if o["manager_id"] == SITE_ORDER_MANAGER_ID:
        if o["courier_id"] == call.from_user.id:
            return await call.answer("❌ Курьер не может подтвердить наличку сам у себя!", show_alert=True)
        await exec_db("UPDATE orders SET manager_id=?, manager_name=? WHERE id=?", (call.from_user.id, call.from_user.full_name, oid))
    elif o["manager_id"] != call.from_user.id: 
        return await call.answer("❌ Только создатель заказа может подтвердить оплату!", show_alert=True)
        
    await exec_db("UPDATE orders SET status='closed' WHERE id=?", (oid,))
    o = await q(oid)
    await edit_msg(o, fmt(o), call=call)

@dp.callback_query(F.data.startswith("edit_txt_"))
async def start_edit_text(call: types.CallbackQuery, state: FSMContext):
    oid = int(call.data.split("_")[2])
    o = await q(oid)
    
    if o["manager_id"] == SITE_ORDER_MANAGER_ID:
        await exec_db("UPDATE orders SET manager_id=?, manager_name=? WHERE id=?", (call.from_user.id, call.from_user.full_name, oid))
        o = await q(oid)
    elif o["manager_id"] != call.from_user.id:
        return await call.answer("❌ Недостаточно прав!", show_alert=True)

    await state.set_state(S.edit_order_text)
    await state.update_data(oid=oid)
    
    p = await bot.send_message(
        chat_id=call.message.chat.id,
        text=f"✏️ [Заказ №{oid}] Введите новый текст для заказа:",
        reply_to_message_id=call.message.message_id
    )
    await state.update_data(p_id=p.message_id)

@dp.message(S.edit_order_text)
async def save_new_text(message: types.Message, state: FSMContext):
    if not message.text:
        return await message.answer("❌ Пожалуйста, отправьте текст заказа.")
        
    data = await state.get_data()
    oid = data['oid']
    await exec_db("UPDATE orders SET text=? WHERE id=?", (message.text, oid))
    
    try: 
        await message.delete()
        if data.get('p_id'):
            await bot.delete_message(message.chat.id, data['p_id'])
    except TelegramBadRequest: pass
    await state.clear()
    
    o = await q(oid)
    await edit_msg(o, fmt(o), kb_initial(oid))

@dp.callback_query(F.data.startswith("cancel_confirm_"))
async def cancel_flow(call: types.CallbackQuery):
    oid = int(call.data.split("_")[-1])
    o = await q(oid)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Да", callback_data=f"del_yes_{oid}"), 
         InlineKeyboardButton(text="❌ Нет", callback_data=f"options_{oid}")]
    ])
    await edit_msg(o, fmt(o, note="Удалить заказ навсегда?"), kb, call=call)

@dp.callback_query(F.data.startswith("del_yes_"))
async def delete_order(call: types.CallbackQuery):
    oid = int(call.data.split("_")[-1])
    await exec_db("DELETE FROM orders WHERE id=?", (oid,))
    try: await call.message.delete()
    except TelegramBadRequest: pass

@dp.callback_query(F.data.startswith("back_to_main_"))
async def back_to_main(call: types.CallbackQuery):
    oid = int(call.data.split("_")[-1])
    o = await q(oid)
    await edit_msg(o, fmt(o), kb_initial(oid), call=call)

# ─── ВЕБ-ИНТЕРФЕЙС ДЛЯ КУРЬЕРОВ ────────────────────────────────────────────

COURIER_HTML = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, minimum-scale=1.0">
<title>Заказы — Курьер</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;600&family=IBM+Plex+Sans:wght@400;500;700&display=swap" rel="stylesheet">
<style>
:root{
  --bg: var(--tg-theme-bg-color, #0d0d0d);
  --surface: var(--tg-theme-secondary-bg-color, #171717);
  --text: var(--tg-theme-text-color, #f0f0f0);
  --hint: var(--tg-theme-hint-color, #707070);
  --link: var(--tg-theme-link-color, #f5c518);
  --btn: var(--tg-theme-button-color, #f5c518);
  --btn-text: var(--tg-theme-button-text-color, #000);
  --accent: var(--tg-theme-button-color, #f5c518);
  --accent-dim: rgba(245,197,24,0.12);
  --border: rgba(127,127,127,0.18);
  --green: #3ddc84;
  --red: #ff5555;
  --font-mono: 'IBM Plex Mono', monospace;
  --font-sans: 'IBM Plex Sans', sans-serif;
}
*{box-sizing:border-box;margin:0;padding:0;-webkit-tap-highlight-color:transparent}
html,body{height:100%}
body{
  background:var(--bg);
  color:var(--text);
  font-family:var(--font-sans);
  overscroll-behavior:none;
  padding-bottom:calc(72px + env(safe-area-inset-bottom));
}
header{
  position:sticky;top:0;z-index:100;
  background:var(--bg);
  border-bottom:1px solid var(--border);
  padding:14px 16px;
  display:flex;align-items:center;justify-content:space-between;
}
.logo{font-family:var(--font-mono);font-size:12px;font-weight:600;letter-spacing:.08em;color:var(--accent);text-transform:uppercase}
.status-dot{width:8px;height:8px;border-radius:50%;background:var(--green);box-shadow:0 0 6px var(--green);animation:pulse 2s infinite;flex-shrink:0}
.status-dot.offline{background:var(--red);box-shadow:0 0 6px var(--red);animation:none}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
.header-right{display:flex;align-items:center;gap:10px}
.refresh-info{font-family:var(--font-mono);font-size:11px;color:var(--hint)}

.counter-bar{padding:14px 16px 10px;display:flex;align-items:baseline;gap:8px}
.counter-num{font-family:var(--font-mono);font-size:40px;font-weight:600;color:var(--accent);line-height:1}
.counter-label{font-size:14px;color:var(--hint);font-weight:500}

.orders-list{padding:0 10px;display:flex;flex-direction:column;gap:8px}
.order-card{
  background:var(--surface);
  border:1px solid var(--border);
  border-radius:14px;
  padding:14px 14px 14px 18px;
  position:relative;overflow:hidden;
  animation:slideIn .22s ease;
  transition:opacity .15s;
  active-scale:.98;
}
.order-card:active{opacity:.75}
.order-card::before{content:'';position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--accent);border-radius:14px 0 0 14px}
@keyframes slideIn{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:translateY(0)}}
.card-header{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px}
.order-id{font-family:var(--font-mono);font-size:11px;font-weight:600;color:var(--accent);background:var(--accent-dim);padding:3px 8px;border-radius:4px;letter-spacing:.06em}
.order-manager{font-size:11px;color:var(--hint);font-family:var(--font-mono)}
.order-text{font-size:15px;line-height:1.55;color:var(--text);white-space:pre-wrap;word-break:break-word}

.empty-state{display:none;flex-direction:column;align-items:center;justify-content:center;padding:80px 20px;gap:14px;text-align:center}
.empty-state.show{display:flex}
.empty-icon{font-size:60px;line-height:1}
.empty-title{font-size:18px;font-weight:700;color:var(--text)}
.empty-sub{font-size:14px;color:var(--hint);line-height:1.5}

.loading-overlay{display:flex;flex-direction:column;align-items:center;padding:60px 20px;gap:14px}
.spinner{width:30px;height:30px;border:2px solid var(--border);border-top-color:var(--accent);border-radius:50%;animation:spin .8s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}

.last-update{
  position:fixed;bottom:0;left:0;right:0;
  background:var(--surface);
  border-top:1px solid var(--border);
  padding:10px 16px calc(10px + env(safe-area-inset-bottom));
  font-family:var(--font-mono);font-size:11px;color:var(--hint);
  display:flex;justify-content:space-between;align-items:center;
}
.error-banner{display:none;margin:10px;padding:12px 14px;background:rgba(255,85,85,.1);border:1px solid rgba(255,85,85,.3);border-radius:10px;font-size:13px;color:var(--red)}
.error-banner.show{display:block}
</style>
</head>
<body>
<header>
  <span class="logo">📦 Свободные заказы</span>
  <div class="header-right">
    <span class="refresh-info" id="countdown">—</span>
    <div class="status-dot" id="dot"></div>
  </div>
</header>

<div class="counter-bar">
  <span class="counter-num" id="count">—</span>
  <span class="counter-label">ждут курьера</span>
</div>

<div class="error-banner" id="errBanner">⚠️ Нет связи с сервером</div>

<main id="main">
  <div class="loading-overlay">
    <div class="spinner"></div>
    <span style="font-size:13px;color:var(--hint)">Загрузка…</span>
  </div>
</main>

<div class="empty-state" id="empty">
  <div class="empty-icon">🏖</div>
  <div class="empty-title">Заказов нет</div>
  <div class="empty-sub">Все заказы разобраны.<br>Обновляется автоматически.</div>
</div>

<div class="last-update">
  <span id="lastTime">Ожидание…</span>
  <span id="lastCount"></span>
</div>

<script>
// ── Telegram WebApp init ──────────────────────────────────────────────
const tg = window.Telegram && window.Telegram.WebApp;
if (tg) {
  tg.ready();
  tg.expand();
}

// ── Core ──────────────────────────────────────────────────────────────
const INTERVAL = 8;
let timer = INTERVAL, tickId;

function escHtml(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
function setOnline(ok) {
  document.getElementById('dot').className = 'status-dot' + (ok ? '' : ' offline');
}
function renderOrders(orders) {
  const main  = document.getElementById('main');
  const empty = document.getElementById('empty');
  const count = document.getElementById('count');
  const err   = document.getElementById('errBanner');
  err.classList.remove('show');
  setOnline(true);
  count.textContent = orders.length;
  if (orders.length === 0) {
    main.innerHTML = '';
    empty.classList.add('show');
    return;
  }
  empty.classList.remove('show');
  main.innerHTML = '<div class="orders-list">' +
    orders.map(o =>
      `<div class="order-card">
        <div class="card-header">
          <span class="order-id">#${escHtml(o.id)}</span>
          <span class="order-manager">👤 ${escHtml(o.manager_name || 'Менеджер')}</span>
        </div>
        <div class="order-text">${escHtml(o.text || '')}</div>
      </div>`
    ).join('') + '</div>';
}
function showError() {
  setOnline(false);
  document.getElementById('errBanner').classList.add('show');
}
async function fetchOrders() {
  try {
    const res  = await fetch('/api/free_orders', { cache: 'no-store' });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    renderOrders(data);
    const now = new Date();
    document.getElementById('lastTime').textContent = 'Обновлено: ' + now.toLocaleTimeString('ru-RU');
    document.getElementById('lastCount').textContent = data.length + ' заказ(ов)';
  } catch(e) {
    showError();
    document.getElementById('lastTime').textContent = '⚠️ Ошибка обновления';
  }
}
function startCountdown() {
  clearInterval(tickId);
  timer = INTERVAL;
  document.getElementById('countdown').textContent = timer + 's';
  tickId = setInterval(() => {
    timer--;
    document.getElementById('countdown').textContent = timer + 's';
    if (timer <= 0) { timer = INTERVAL; fetchOrders(); }
  }, 1000);
}

fetchOrders();
startCountdown();
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) { fetchOrders(); startCountdown(); }
});
</script>
</body>
</html>"""


async def handle_free_orders(request):
    """Возвращает JSON-список заказов со статусом 'free'"""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, text, manager_name FROM orders WHERE status='free' ORDER BY id DESC"
        ) as cursor:
            rows = await cursor.fetchall()
            orders = [dict(row) for row in rows]
    return web.Response(
        text=json.dumps(orders, ensure_ascii=False),
        content_type="application/json",
        headers={"Access-Control-Allow-Origin": "*"},
    )


async def handle_courier_page(request):
    """Отдаёт HTML-страницу курьерского интерфейса"""
    return web.Response(text=COURIER_HTML, content_type="text/html")


# ─── КОМАНДА /orders — КНОПКА WEB APP ───────────────────────────────────────

@dp.message(F.text == "/orders")
async def cmd_orders(message: types.Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="📦 Открыть заказы",
            web_app=WebAppInfo(url=WEBAPP_URL)
        )
    ]])
    await message.answer("Нажми кнопку — откроется список свободных заказов:", reply_markup=kb)


# ─── ЗАПУСК ─────────────────────────────────────────────────────────────────
async def main():
    await init_db()
    
    app = web.Application()
    app.router.add_route('*', '/ext_order', handle_ext_order)
    app.router.add_get('/api/free_orders', handle_free_orders)
    app.router.add_get('/courier', handle_courier_page)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', 8080)
    await site.start()
    print("API Сервер запущен!")
    
    await bot.delete_webhook(drop_pending_updates=True)
    
    try:
        print("Бот начинает работу!")
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()
        await bot.session.close()

if __name__ == "__main__": 
    try: asyncio.run(main())
    except KeyboardInterrupt: print("\nБот выключен.")