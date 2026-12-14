import json
from datetime import UTC, datetime
from html import escape

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

import kosell
from shop import api, now

LABELS = dict(
    old="До запуска",
    new="В очереди",
    review="Проверить",
    empty="Нет товара",
    sending="Отправка",
    done="Выполнено",
    panel="У поставщика",
    unknown="Сверить вручную",
    stop="Остановлено",
    manual="Вручную",
)
ATTENTION = "state IN ('review','empty','unknown')"


def btn(text, key, style=None):
    return InlineKeyboardButton(text, callback_data=key, style=style)


def stamp(t):
    return (
        datetime.fromtimestamp(int(t), UTC).strftime("%d.%m · %H:%M")
        if t
        else "нет данных"
    )


def allowed(owner, chat, user):
    return chat.type == "private" and chat.id == user.id == owner


class Dashboard:
    def __init__(self, c, db, bot):
        self.c, self.db, self.bot, self.owner = c, db, bot, c["owner"]
        self.pending = None
        bot.message_handler(func=lambda m: allowed(self.owner, m.chat, m.from_user))(
            self.message
        )
        bot.callback_query_handler(
            func=lambda q: (
                q.message and allowed(self.owner, q.message.chat, q.from_user)
            )
        )(self.callback)

    def send(self, text, kb=None):
        self.bot.send_message(
            self.owner,
            text,
            reply_markup=kb,
            protect_content=True,
            disable_web_page_preview=True,
        )

    def notify(self, oid):
        try:
            self.send(*self.page("sale:" + oid))
        except Exception:
            self.db.set("alert_failed", now())

    def message(self, m):
        if self.pending and not m.text.startswith("/"):
            sku = self.pending
            self.pending = None
            try:
                self.bot.delete_message(self.owner, m.message_id)
            except Exception:
                self.send("Не удалось удалить сообщение с кодами. Удалите его вручную.")
            try:
                added = self.db.add(sku, m.text.splitlines())
            except ValueError:
                return self.send(
                    "Слишком длинная строка. Максимум 500 символов. Ничего не добавлено."
                )
            self.send(f"📦 <b>{sku}</b>  ·  +{added}  ·  доступно {self.db.count(sku)}")
            return self.send(*self.page("stock"))
        self.pending = None
        self.send(*self.page("home"))

    def callback(self, q):
        self.pending = None
        try:
            self.bot.answer_callback_query(q.id)
        except Exception:
            pass
        try:
            text, kb = self.page(q.data)
            self.bot.edit_message_text(
                text,
                self.owner,
                q.message.message_id,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        except Exception as e:
            if "message is not modified" not in str(e):
                self.send("Не удалось открыть раздел. Вернитесь в меню через /start.")

    def page(self, key):
        kb = InlineKeyboardMarkup()
        row = kb.row
        action, _, arg = key.partition(":")
        db = self.db
        if action in ("on", "off"):
            if action == "on" and (
                not db.get("sync")
                or now() - int(db.get("sync")) > 3 * self.c["interval"]
                or db.get("error")
            ):
                return "Сначала дождитесь успешной синхронизации FunPay.", kb.row(
                    btn("‹ В меню", "home")
                )
            db.set("run", int(action == "on"))
            action = "home"
        if action == "home":
            run = db.get("run") == "1"
            counts = {
                r[0]: r[1]
                for r in db.rows("SELECT state,count(*) FROM sales GROUP BY state")
            }
            needs = sum(counts.get(k, 0) for k in ("review", "unknown", "empty"))
            text = "<b>◆  PULSE</b>   /   FUNPAY\n" + (
                "🟢  Автоматизация включена" if run else "⏸  Автоматизация на паузе"
            )
            text += f"\n\n<b>{counts.get('new', 0)}</b> в очереди   ·   <b>{needs}</b> проверить\n<b>{counts.get('done', 0)}</b> выполнено   ·   <b>{counts.get('panel', 0)}</b> у поставщика"
            text += f"\n\nОбновлено  <code>{stamp(db.get('sync'))}</code> UTC"
            if db.get("error"):
                text += "\n⚠️ FunPay недоступен. Проверьте авторизацию и сеть."
            if db.get("alert_failed"):
                text += "\n⚠️ Сбой уведомления " + stamp(db.get("alert_failed"))
            row(
                btn(f"🔎 Проверить · {needs}", "attention", "primary"),
                btn("🧾 Заказы", "orders"),
            )
            row(btn("📦 Склад", "stock"), btn("↗ Лоты", "lots"))
            row(btn("📊 Отчёт", "stats"), btn("🔌 Панели", "panels"))
            row(
                btn("Пауза", "off", "danger")
                if run
                else btn("Запустить", "confirm", "success"),
                btn("↻ Обновить", "home"),
            )
            return text, kb
        if action == "confirm":
            text = "<b>Запустить автоматизацию?</b>\nБот обработает очередь, включая продажи за время паузы. Возможны списания у поставщиков. Сначала проверьте заказы."
            row(btn("Включить", "on", "success"))
        elif action in ("orders", "attention", "stock", "lots"):
            offset = int(arg or 0)
            if action == "stock":
                items = list(self.c["products"].items())
                text = "<b>📦  Склад</b>\nВыберите товар для пополнения. 🟠 — низкий остаток."
                for sku, p in items[offset : offset + 7]:
                    if "panel" in p:
                        text += f"\n🔌 {sku} → {escape(p['panel'])}"
                    else:
                        if "lot" in p:
                            lot = p["lot"]
                            if db.get(f"issue:{lot}"):
                                text += f"\n⚠️ {sku} · проверьте лот {lot}"
                            elif db.get(f"hidden:{lot}") == sku:
                                text += f"\n◌ {sku} · скрыт до пополнения"
                        n = db.count(sku)
                        row(
                            btn(
                                f"{'🟠' if n <= p.get('low', 3) else '🟢'} {sku}   ·   {n} шт.   ＋",
                                "add:" + sku,
                            )
                        )
            elif action == "lots":
                items = json.loads(db.get("lots", "[]"))
                text = "<b>↗  Витрина FunPay</b>\nИгра / раздел · обновление раз в час"
                for game, section, title, price in items[offset : offset + 7]:
                    text += f"\n\n<code>{game} / {section}</code>   ·   {escape(price)}\n{escape(title[:90])}"
                row(btn("Расписание поднятий", "boost"))
            else:
                clause = " WHERE " + ATTENTION if action == "attention" else ""
                items = db.rows(
                    "SELECT id,state FROM sales"
                    + clause
                    + " ORDER BY rowid DESC LIMIT ? OFFSET ?",
                    8,
                    offset,
                )
                text = (
                    "<b>🔎  Требуют внимания</b>"
                    if clause
                    else "<b>🧾  История заказов</b>"
                )
                for r in items[:7]:
                    row(btn(f"#{r['id']}  ·  {LABELS[r['state']]}", "sale:" + r["id"]))
            if not items:
                text += "\n\nЗдесь пока пусто."
            nav = []
            if offset:
                nav.append(btn("‹ Назад", f"{action}:{offset - 7}"))
            if len(items) > (7 if action in ("orders", "attention") else offset + 7):
                nav.append(btn("Дальше ›", f"{action}:{offset + 7}"))
            if nav:
                row(*nav)
        elif action == "boost":
            text = "<b>Поднятие лотов</b>   /   UTC"
            for game in self.c["categories"][:40]:
                r = db.rows("SELECT * FROM boosts WHERE game=?", game)
                text += f"\n{game}  ·  " + (
                    r[0]["note"] + " → " + stamp(r[0]["due"]) if r else "В планах"
                )
            if not self.c["categories"]:
                text += "\nДобавьте ID игр в categories в config.toml."
        elif action == "panels":
            text = "<b>🔌  Поставщики</b>\nБаланс по запросу"
            for name in self.c["panels"]:
                row(btn(name, "balance:" + name))
        elif action == "balance" and arg == "kosell":
            panel = self.c["panels"][arg]
            data = kosell.call(panel, "account/balance")
            text = f"<b>KOSell  /  Кошельки</b>\n{escape(str(data['balance_rub']))} RUB   ·   {escape(str(data['balance_usd']))} USD"
            row(btn("Игры и наличие", "games:0"))
        elif action == "games":
            offset = int(arg)
            games = kosell.call(
                self.c["panels"]["kosell"], "rental/products?currency=RUB"
            )
            text = "<b>KOSell  /  Каталог</b>"
            for game in games[offset : offset + 10]:
                text += f"\n\n<code>{int(game['id'])}</code>  {escape(game['name'][:80])}\n{escape(str(game['price_per_hour_rub']))} ₽/ч   ·   доступно {int(game['available_accounts'])}"
            if offset:
                row(btn("‹ Назад", f"games:{offset - 10}"))
            if len(games) > offset + 10:
                row(btn("Дальше ›", f"games:{offset + 10}"))
        elif action == "balance":
            data = api(self.c["panels"][arg], "balance")
            text = f"<b>{escape(arg)}</b>\n{escape(str(data['balance']))} {escape(data['currency'])}"
        elif action == "stats":
            text = "<b>📊  За последние 7 дней</b>\nСумма выполненных ботом заказов по дате обнаружения, без учёта возвратов и затрат."
            for cur, n, total in db.rows(
                "SELECT currency,count(*),sum(price) FROM sales WHERE state='done' AND created>=? GROUP BY currency",
                now() - 604800,
            ):
                text += f"\n\n<b>{total:,.2f} {escape(cur)}</b>   ·   {n} заказов"
        elif action == "add":
            p = self.c["products"][arg]
            if "panel" in p:
                raise ValueError
            self.pending = arg
            text = f"<b>＋  {escape(p['title'])}</b>\nПришлите коды одним сообщением, каждый с новой строки. Дубликаты пропущу. Для отмены вернитесь в меню."
        elif action in ("sale", "queue", "manual", "ask"):
            if action == "queue":
                db.rows(
                    "UPDATE sales SET state='new',note='' WHERE id=? AND state IN ('review','empty')",
                    arg,
                )
            if action == "manual":
                db.rows(
                    "UPDATE sales SET state='manual' WHERE id=? AND state IN ('review','empty','unknown','new')",
                    arg,
                )
            r = db.rows("SELECT * FROM sales WHERE id=?", arg)[0]
            text = f"<b>#{escape(arg)}   ·   {LABELS[r['state']]}</b>\n{escape(r['title'][:300])}\n\n{r['price']} {escape(r['currency'])}   ·   {stamp(r['created'])} UTC\n{escape(r['note'])}"
            if r["external"]:
                text += (
                    f"\nПоставщик · {escape(r['provider'])} #{escape(r['external'])}"
                )
            if r["sku"] and not r["provider"]:
                n = db.count(r["sku"])
                text += f"\n{r['sku']} · осталось {n}"
                if n <= self.c["products"].get(r["sku"], {}).get("low", 3):
                    text += " 🟠"
            row(
                InlineKeyboardButton(
                    "Открыть в FunPay ↗", url=f"https://funpay.com/orders/{arg}/"
                )
            )
            if r["state"] in ("review", "empty"):
                row(btn("Вернуть в очередь", "queue:" + arg))
            if r["state"] in ("new", "empty", "review", "unknown"):
                row(
                    btn("Подтверждаю ручное решение", "manual:" + arg, "danger")
                    if action == "ask"
                    else btn("Решено вручную", "ask:" + arg)
                )
            row(btn("‹ Заказы", "orders"))
        else:
            raise ValueError
        row(btn("⌂  Главное меню", "home"))
        return text, kb
