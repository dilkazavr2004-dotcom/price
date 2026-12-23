"""Бот учёта заказов для Telegram-групп (aiogram 3 + SQLite).
Продавцы = администраторы группы. Подрядчик = не админ."""
import asyncio, csv, io, logging, os, sqlite3
from decimal import Decimal, InvalidOperation
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandObject
from aiogram.types import (BufferedInputFile, CallbackQuery, Message,
                           InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb,
                           BotCommand, ForceReply, KeyboardButton, ReplyKeyboardMarkup)

CUR = "₽"
db = sqlite3.connect(os.getenv("DB_PATH", "orders.db"))
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY, chat INTEGER, amount INTEGER, title TEXT,
  status TEXT DEFAULT 'new', seller TEXT, worker_id INTEGER, worker TEXT,
  confirmed_by TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS payments(
  id INTEGER PRIMARY KEY, chat INTEGER, amount INTEGER, status TEXT DEFAULT 'wait',
  seller TEXT, worker_id INTEGER, worker TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS products(
  id INTEGER PRIMARY KEY, chat INTEGER, price INTEGER, name TEXT);
CREATE TABLE IF NOT EXISTS chats(id INTEGER PRIMARY KEY, title TEXT);
""")

# Своя нумерация (num) в каждой группе; id остаётся внутренним номером для кнопок.
for _t in ("orders", "payments", "products"):
    if "num" not in [r["name"] for r in db.execute(f"PRAGMA table_info({_t})")]:
        with db:
            db.execute("BEGIN")
            db.execute(f"ALTER TABLE {_t} ADD COLUMN num INTEGER")
            db.execute(f"UPDATE {_t} SET num=(SELECT COUNT(*) FROM {_t} x "
                       f"WHERE x.chat={_t}.chat AND x.id<={_t}.id)")

OWNER_ID = int(os.getenv("OWNER_ID", "0"))
used_menus = set()
prompts = {}  # (чат, сообщение бота) -> (действие, кто спрашивал, данные)
dp = Dispatcher()
GROUP = F.chat.type.in_({"group", "supergroup"})

def run(sql, *args):
    with db:
        return db.execute(sql, args)

def add_row(table, chat, **fields):
    """Добавляет запись со следующим номером именно этой группы."""
    names = ",".join(fields)
    marks = ",".join("?" * len(fields))
    return run(f"INSERT INTO {table}(chat,num,{names}) VALUES(?,"
               f"(SELECT COALESCE(MAX(num),0)+1 FROM {table} WHERE chat=?),{marks})",
               chat, chat, *fields.values())

def money(k):
    return f"{k / 100:,.2f}".replace(",", " ") + " " + CUR

def parse_amount(text):
    try:
        value = Decimal(text.replace(",", "."))
        if value.is_finite() and 0 < value <= 10**9 and value == value.quantize(Decimal("0.01")):
            return int(value * 100)
    except InvalidOperation:
        pass

async def is_admin(bot, chat_id, user_id):
    member = await bot.get_chat_member(chat_id, user_id)
    return member.status in ("creator", "administrator")

def keyboard(*buttons):
    return column(buttons)  # по одной в строке: двуязычный текст не обрезается

def card(o):
    status = {"new": "🕓 в работе", "done": "❓ ждёт подтверждения продавца",
              "ok": "✅ подтверждён", "cancel": "❌ отменён"}[o["status"]]
    text = (f"<b>Заказ №{o['num']}</b> — {money(o['amount'])}\n{escape(o['title'])}\n"
            f"Создал: {escape(o['seller'])}\nСтатус: {status}")
    if o["worker"]:
        text += f"\nВыполнил: {escape(o['worker'])}"
    if o["confirmed_by"]:
        text += f"\nПодтвердил: {escape(o['confirmed_by'])}"
    return text

def buttons(o):
    i = o["id"]
    if o["status"] == "new":
        return keyboard(("Выполнено / Done", f"done:{i}"), ("Отменить / Cancel", f"cancel:{i}"))
    if o["status"] == "done":
        return keyboard(("Подтверждаю / Confirm", f"ok:{i}"), ("Вернуть в работу / Send back", f"back:{i}"))

def column(rows):
    return Kb(inline_keyboard=[[Btn(text=t, callback_data=d)] for t, d in rows])

MENU = column([("🛒 Новый заказ / New order", "m:order"), ("💸 Оплатить / Pay", "m:pay"),
               ("📊 Отчёт / Report", "m:report"), ("📋 Прайс / Prices", "m:price"),
               ("➕ Добавить товар / Add product", "m:add"), ("🗑 Удалить товар / Delete product", "m:del"),
               ("📁 Выгрузить историю / Export history", "m:export")])
OWNER_KB = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="📊 Все группы / All groups")]], resize_keyboard=True)

@dp.message(Command("menu", "start", "help"), GROUP)
async def menu_cmd(m: Message):
    remember(m.chat)
    await m.answer("Меню бота:", reply_markup=MENU)

def products(chat):
    return run("SELECT * FROM products WHERE chat=? ORDER BY name", chat).fetchall()

async def show_products(m):
    rows = products(m.chat.id)
    if not rows:
        return await m.answer("Прайс пуст.", reply_markup=column([("➕ Добавить товар / Add product", "m:add")]))
    await m.answer("Выберите товар:", reply_markup=column(
        [(f"{p['name']} — {money(p['price'])}", f"new:{p['id']}") for p in rows]))

async def ask(c, action, text, data=None):
    mention = f'<a href="tg://user?id={c.from_user.id}">{escape(c.from_user.full_name)}</a>'
    sent = await c.message.answer(f"{mention}, {text}", reply_markup=ForceReply(selective=True))
    prompts[(sent.chat.id, sent.message_id)] = (action, c.from_user.id, data)

async def create_payment(m, seller, worker_id, amount):
    worker = next((r["name"] for r in balances(m.chat.id) if r["id"] == worker_id), None)
    if worker is None:
        return await m.answer("Подрядчик не найден.")
    cur = add_row("payments", m.chat.id, amount=amount, seller=seller,
                  worker_id=worker_id, worker=worker)
    await m.answer(f"Оплата {money(amount)} для {escape(worker)}. Получили?",
                   reply_markup=keyboard(("Получил / Received", f"pay:yes:{cur.lastrowid}"),
                                         ("Не получил / Not received", f"pay:no:{cur.lastrowid}")))

def to_pay(chat, worker_id):
    debt = sum(r["earned"] - r["paid"] for r in balances(chat) if r["id"] == worker_id)
    waiting = run("SELECT COALESCE(SUM(amount),0) FROM payments WHERE chat=? AND worker_id=? "
                  "AND status='wait'", chat, worker_id).fetchone()[0]
    return max(debt - waiting, 0)

@dp.callback_query(F.data.startswith("m:"))
async def menu_button(c: CallbackQuery, bot: Bot):
    m, action = c.message, c.data[2:]
    remember(m.chat)
    if action in ("order", "add", "del", "pay") and not await is_admin(bot, m.chat.id, c.from_user.id):
        return await c.answer("Это может только продавец.", show_alert=True)
    await c.answer()
    if action == "order":
        await show_products(m)
    elif action == "report":
        await report_cmd(m)
    elif action == "export":
        await export_cmd(m)
    elif action == "price":
        text = "\n".join(f"• {escape(p['name'])} — {money(p['price'])}" for p in products(m.chat.id))
        await m.answer(text or "Прайс пуст.")
    elif action == "add":
        await ask(c, "add", "ответьте на это сообщение: цена и название, например 500 Подписка")
    elif action == "del":
        rows = [(f"❌ {p['name']}", f"rm:{p['id']}") for p in products(m.chat.id)]
        await m.answer("Что удалить?" if rows else "Прайс пуст.", reply_markup=column(rows))
    elif action == "pay":
        rows = [(f"{r['name']} — {money(due)}", f"who:{r['id']}")
                for r in balances(m.chat.id) if (due := to_pay(m.chat.id, r["id"]))]
        await m.answer("Кому платим?" if rows else "Долгов нет (или оплата ждёт подтверждения).",
                       reply_markup=column(rows))

@dp.callback_query(F.data.regexp(r"^(rm|who|full|part):\d+$"))
async def extra_button(c: CallbackQuery, bot: Bot):
    action, number = c.data.split(":")
    m, number = c.message, int(number)
    if not await is_admin(bot, m.chat.id, c.from_user.id):
        return await c.answer("Это может только продавец.", show_alert=True)
    if action == "rm":
        run("DELETE FROM products WHERE id=? AND chat=?", number, m.chat.id)
        await m.edit_text("Товар удалён.")
    elif action == "who":
        await m.answer(f"К оплате: {money(to_pay(m.chat.id, number))}", reply_markup=column(
            [("Оплатил всю сумму / Paid in full", f"full:{number}"), ("Другая сумма / Other amount", f"part:{number}")]))
    elif action == "part":
        await ask(c, "pay", "ответьте на это сообщение суммой оплаты", number)
    else:
        key, due = (m.chat.id, m.message_id), to_pay(m.chat.id, number)
        if key in used_menus or not due:
            return await c.answer("Уже отмечено.", show_alert=True)
        used_menus.add(key)
        await create_payment(m, c.from_user.full_name, number, due)
    await c.answer()

@dp.message(GROUP, F.text, F.reply_to_message, ~F.text.startswith("/"))
async def prompt_reply(m: Message, bot: Bot):
    key = (m.chat.id, m.reply_to_message.message_id)
    if key not in prompts or prompts[key][1] != m.from_user.id:
        return
    if not await is_admin(bot, m.chat.id, m.from_user.id):
        return
    action, _, data = prompts[key]
    if action == "add":
        parts = m.text.split(maxsplit=1)
        price = parse_amount(parts[0])
        if not price or len(parts) < 2 or len(products(m.chat.id)) >= 50:
            return await m.reply("Нужно: цена и название (в прайсе до 50 товаров). Ответьте ещё раз.")
        add_row("products", m.chat.id, price=price, name=parts[1][:40])
        prompts.pop(key)
        await m.answer("Товар добавлен.", reply_markup=MENU)
    else:
        amount = parse_amount(m.text.strip())
        if not amount:
            return await m.reply("Нужно число, например 3000. Ответьте ещё раз.")
        prompts.pop(key)
        await create_payment(m, m.from_user.full_name, data, amount)

@dp.message(F.text.in_({"📊 Все группы", "📊 Все группы / All groups"}), F.chat.type == "private")
async def total_button(m: Message):
    await total_cmd(m)

@dp.message(Command("start", "help"))
async def help_cmd(m: Message):
    if m.from_user.id == OWNER_ID:
        return await m.answer("Нажмите кнопку для общего отчёта.", reply_markup=OWNER_KB)
    await m.answer(f"Ваш ID: {m.from_user.id}\nДобавьте меня в группу и отправьте /menu")

@dp.message(Command("order"), GROUP)
async def order_cmd(m: Message, command: CommandObject, bot: Bot):
    if m.sender_chat or not await is_admin(bot, m.chat.id, m.from_user.id):
        return await m.reply("Только продавец (админ, не анонимный).")
    remember(m.chat)
    if not command.args:
        rows = run("SELECT * FROM products WHERE chat=? ORDER BY name", m.chat.id).fetchall()
        if not rows:
            return await m.reply("Прайс пуст. Добавьте товар: /price add 500 Название")
        menu = Kb(inline_keyboard=[[Btn(text=f"{p['name']} — {money(p['price'])}",
                                        callback_data=f"new:{p['id']}")] for p in rows])
        return await m.answer("Выберите товар:", reply_markup=menu)
    parts = command.args.split(maxsplit=1)
    amount = parse_amount(parts[0]) if parts else None
    if not amount or len(parts) < 2:
        return await m.reply("Пример: /order 500 Подписка на месяц")
    cur = add_row("orders", m.chat.id, amount=amount, title=parts[1][:500],
                  seller=m.from_user.full_name)
    o = run("SELECT * FROM orders WHERE id=?", cur.lastrowid).fetchone()
    await m.answer(card(o), reply_markup=buttons(o))

def remember(chat):
    run("INSERT OR REPLACE INTO chats(id,title) VALUES(?,?)", chat.id, chat.title)

@dp.message(Command("price"), GROUP)
async def price_cmd(m: Message, command: CommandObject, bot: Bot):
    remember(m.chat)
    args = (command.args or "").split(maxsplit=2)
    if not args:
        rows = run("SELECT * FROM products WHERE chat=? ORDER BY name", m.chat.id).fetchall()
        text = "\n".join(f"{p['num']}. {escape(p['name'])} — {money(p['price'])}" for p in rows)
        return await m.answer(text or "Прайс пуст.")
    if m.sender_chat or not await is_admin(bot, m.chat.id, m.from_user.id):
        return await m.reply("Прайс меняет только продавец (админ, не анонимный).")
    if args[0] == "add" and len(args) == 3 and (price := parse_amount(args[1])):
        count = run("SELECT COUNT(*) FROM products WHERE chat=?", m.chat.id).fetchone()[0]
        if count >= 50:
            return await m.reply("В прайсе максимум 50 товаров.")
        add_row("products", m.chat.id, price=price, name=args[2][:40])
        return await m.reply("Добавлено. Список: /price")
    if args[0] == "del" and len(args) == 2 and args[1].isdecimal() and len(args[1]) < 10:
        cur = run("DELETE FROM products WHERE num=? AND chat=?", int(args[1]), m.chat.id)
        return await m.reply("Удалено." if cur.rowcount else "Нет такого номера.")
    await m.reply("Примеры: /price add 500 Название или /price del 3")

@dp.callback_query(F.data.regexp(r"^new:\d+$"))
async def product_button(c: CallbackQuery, bot: Bot):
    chat = c.message.chat
    if not await is_admin(bot, chat.id, c.from_user.id):
        return await c.answer("Товар выбирает продавец.", show_alert=True)
    p = run("SELECT * FROM products WHERE id=? AND chat=?",
            int(c.data.split(":")[1]), chat.id).fetchone()
    key = (chat.id, c.message.message_id)
    if not p or key in used_menus:
        return await c.answer("Меню устарело, отправьте /order ещё раз.", show_alert=True)
    used_menus.add(key)
    cur = add_row("orders", chat.id, amount=p["price"], title=p["name"],
                  seller=c.from_user.full_name)
    o = run("SELECT * FROM orders WHERE id=?", cur.lastrowid).fetchone()
    await c.message.edit_text(card(o), reply_markup=buttons(o))
    await c.answer()

@dp.callback_query(F.data.regexp(r"^(done|ok|back|cancel):\d+$"))
async def order_button(c: CallbackQuery, bot: Bot):
    action, oid = c.data.split(":")
    chat = c.message.chat.id
    admin = await is_admin(bot, chat, c.from_user.id)
    if (action == "done") == admin:
        who = "подрядчик" if action == "done" else "продавец"
        return await c.answer(f"Эту кнопку нажимает {who}.", show_alert=True)
    name, key = c.from_user.full_name, (int(oid), chat)
    if action == "done":
        cur = run("UPDATE orders SET status='done',worker_id=?,worker=? "
                  "WHERE id=? AND chat=? AND status='new'", c.from_user.id, name, *key)
    elif action == "ok":
        cur = run("UPDATE orders SET status='ok',confirmed_by=? WHERE id=? AND chat=? "
                  "AND status='done' AND worker_id!=?", name, *key, c.from_user.id)
    elif action == "back":
        cur = run("UPDATE orders SET status='new',worker_id=NULL,worker=NULL "
                  "WHERE id=? AND chat=? AND status='done'", *key)
    else:
        cur = run("UPDATE orders SET status='cancel' WHERE id=? AND chat=? AND status='new'", *key)
    if not cur.rowcount:
        return await c.answer("Действие недоступно.")
    o = run("SELECT * FROM orders WHERE id=?", int(oid)).fetchone()
    await c.message.edit_text(card(o), reply_markup=buttons(o))
    await c.answer()

@dp.message(Command("paid"), GROUP)
async def paid_cmd(m: Message, command: CommandObject, bot: Bot):
    if m.sender_chat or not await is_admin(bot, m.chat.id, m.from_user.id):
        return await m.reply("Только продавец (админ, не анонимный).")
    target = m.reply_to_message
    amount = parse_amount((command.args or "").strip())
    if not amount or not target or target.from_user.is_bot:
        return await m.reply("Ответьте на сообщение подрядчика: /paid 3000")
    u = target.from_user
    cur = add_row("payments", m.chat.id, amount=amount, seller=m.from_user.full_name,
                  worker_id=u.id, worker=u.full_name)
    await m.answer(f"Оплата {money(amount)} для {escape(u.full_name)}. Получили?",
                   reply_markup=keyboard(("Получил / Received", f"pay:yes:{cur.lastrowid}"),
                                         ("Не получил / Not received", f"pay:no:{cur.lastrowid}")))

@dp.callback_query(F.data.startswith("pay:"))
async def pay_button(c: CallbackQuery):
    _, answer, pid = c.data.split(":")
    cur = run("UPDATE payments SET status=? WHERE id=? AND chat=? AND worker_id=? "
              "AND status='wait'", answer, int(pid), c.message.chat.id, c.from_user.id)
    if not cur.rowcount:
        return await c.answer("Отвечает только получатель, один раз.", show_alert=True)
    p = run("SELECT * FROM payments WHERE id=?", int(pid)).fetchone()
    result = "получена ✅" if answer == "yes" else "НЕ получена ❌"
    await c.message.edit_text(f"Оплата {money(p['amount'])} для {escape(p['worker'])}: {result}")
    await c.answer()

def balances(chat):
    res = {}
    for r in run("SELECT worker_id, MAX(worker) name, COUNT(*) n, SUM(amount) s FROM orders "
                 "WHERE chat=? AND status='ok' GROUP BY worker_id", chat):
        res[r["worker_id"]] = {"id": r["worker_id"], "name": r["name"], "n": r["n"], "earned": r["s"], "paid": 0}
    for r in run("SELECT worker_id, MAX(worker) name, SUM(amount) s FROM payments "
                 "WHERE chat=? AND status='yes' GROUP BY worker_id", chat):
        res.setdefault(r["worker_id"], {"id": r["worker_id"], "name": r["name"], "n": 0, "earned": 0, "paid": 0})["paid"] = r["s"]
    return list(res.values())

def report_text(chat, title):
    rows = balances(chat)
    lines = [f"<b>{escape(title)}</b>"]
    for r in rows:
        debt = r["earned"] - r["paid"]
        lines.append(f"\n{escape(r['name'])}\nЗаказов: {r['n']} на {money(r['earned'])}\n"
                     f"Оплачено: {money(r['paid'])}\n"
                     f"<b>{'К оплате' if debt >= 0 else 'Переплата'}: {money(abs(debt))}</b>")
    waiting = run("SELECT COUNT(*) FROM orders WHERE chat=? AND status IN('new','done')",
                  chat).fetchone()[0]
    lines.append(f"\nНезакрытых заказов: {waiting}")
    return "\n".join(lines), rows

async def send_long(m, text):
    part = ""
    for line in text.split("\n"):
        if len(part) + len(line) > 3800:
            await m.answer(part)
            part = ""
        part += line + "\n"
    await m.answer(part)

@dp.message(Command("report"), GROUP)
async def report_cmd(m: Message):
    remember(m.chat)
    await send_long(m, report_text(m.chat.id, m.chat.title)[0])

@dp.message(Command("id"), F.chat.type == "private")
async def id_cmd(m: Message):
    await m.answer(f"Ваш ID: {m.from_user.id}")

@dp.message(Command("total"), F.chat.type == "private")
async def total_cmd(m: Message):
    if m.from_user.id != OWNER_ID:
        return await m.answer("Команда только для владельца.")
    titles = {r["id"]: r["title"] for r in run("SELECT * FROM chats")}
    blocks, everyone = [], []
    for r in run("SELECT chat FROM orders UNION SELECT chat FROM payments").fetchall():
        text, rows = report_text(r["chat"], titles.get(r["chat"]) or str(r["chat"]))
        blocks.append(text)
        everyone += rows
    if not blocks:
        return await m.answer("Данных пока нет.")
    debts = [r["earned"] - r["paid"] for r in everyone]
    blocks.append(f"<b>ИТОГО по всем группам</b>\n"
                  f"Выполнено заказов: {sum(r['n'] for r in everyone)} "
                  f"на {money(sum(r['earned'] for r in everyone))}\n"
                  f"Оплачено: {money(sum(r['paid'] for r in everyone))}\n"
                  f"К оплате: {money(sum(d for d in debts if d > 0))}\n"
                  f"Переплаты: {money(-sum(d for d in debts if d < 0))}")
    await send_long(m, "\n\n".join(blocks))

@dp.message(Command("export"), GROUP)
async def export_cmd(m: Message):
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["тип", "номер", "дата (UTC)", "сумма", "статус", "продавец", "подрядчик", "описание"])
    safe = lambda s: "'" + s if s and s[0] in "=+-@" else s
    for table, kind in (("orders", "заказ"), ("payments", "оплата")):
        for r in run(f"SELECT * FROM {table} WHERE chat=? ORDER BY id", m.chat.id):
            title = r["title"] if table == "orders" else ""
            w.writerow([kind, r["num"], r["created"], f"{r['amount'] / 100:.2f}".replace(".", ","),
                        r["status"], safe(r["seller"]), safe(r["worker"]), safe(title)])
    await m.answer_document(BufferedInputFile(out.getvalue().encode("utf-8-sig"), "history.csv"))

@dp.message(F.migrate_to_chat_id)
async def migrate(m: Message):
    run("DELETE FROM chats WHERE id=?", m.chat.id)
    for table in ("orders", "payments", "products"):
        run(f"UPDATE {table} SET chat=? WHERE chat=?", m.migrate_to_chat_id, m.chat.id)

async def main():
    logging.basicConfig(level=logging.INFO)
    bot = Bot(os.environ["BOT_TOKEN"], default=DefaultBotProperties(parse_mode="HTML"))
    await bot.set_my_commands([BotCommand(command="menu", description="Открыть меню / Open menu")])
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
