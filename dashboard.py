import json
from datetime import UTC, datetime
from html import escape
from secrets import token_hex
from time import monotonic

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

import catalog
import finance
import kosell
import notices
import payout
import publishing
import support
import uploads_ui
from inbox import Inbox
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


def report_text(db, days):
    if days not in (1, 7, 30):
        raise ValueError
    today = now() // 86400
    first = today - days + 1
    since = first * 86400
    lines = [f"<b>📊  Выдачи   /   {stamp(since)[:5]} — {stamp(now())[:5]} UTC</b>"]
    counts = dict(
        db.rows(
            "SELECT created/86400,count(*) FROM sales WHERE state='done' AND created>=? GROUP BY 1",
            since,
        )
    )
    values = [counts.get(d, 0) for d in range(first, today + 1)]
    peak = max(values)
    if not peak:
        return lines[0] + "\n\nЗа этот период ещё нет выполненных заказов."
    if days > 1:
        chart = "".join("▁▂▃▄▅▆▇█"[int(7 * v / peak)] if v else "·" for v in values)
        lines.append(f"\n<code>{chart}</code>\nМаксимум за день  ·  {peak}")
    for cur, n, total in db.rows(
        "SELECT currency,count(*),sum(price) FROM sales WHERE state='done' AND created>=? GROUP BY currency",
        since,
    ):
        lines.append(
            f"\n<b>{total:,.2f} {escape(cur)}</b>   ·   {n} шт.\nСредний чек   {total / n:,.2f} {escape(cur)}"
        )
    lines.append("\n<b>Лидеры по числу заказов</b>")
    for sku, n in db.rows(
        "SELECT sku,count(*) FROM sales WHERE state='done' AND created>=? GROUP BY sku ORDER BY 2 DESC,sku LIMIT 5",
        since,
    ):
        lines.append(f"<code>{escape(sku or '—')}</code>   ·   {n}")
    lines.append("\nПо дате обнаружения заказа, без вычета возвратов и затрат.")
    return "\n".join(lines)


class Dashboard:
    def __init__(self, c, db, bot):
        self.c, self.db, self.bot, self.owner = c, db, bot, c["owner"]
        self.sections = {}
        self.currency = None
        self.pending = self.draft = None
        bot.message_handler(
            content_types=["document"],
            func=lambda m: allowed(self.owner, m.chat, m.from_user),
        )(self.document)
        self.inbox = Inbox(db)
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

    def report(self, text, key=None):
        if not key:
            return self.db.alert("issues", text, "inbox")
        if not notices.enabled(self.db, "chat"):
            return
        kb = InlineKeyboardMarkup()
        if key:
            kb.row(btn("Ответить", "reply:" + key, "primary"))
        kb.row(btn("⌂ Меню", "home"))
        try:
            self.send(text, kb)
        except Exception:
            self.db.set("alert_failed", now())

    def document(self, m):
        if (
            not self.pending
            or self.pending[0] != "upnew"
            or self.pending[2] < monotonic()
        ):
            return self.send("Сначала выберите раздел в меню «Публикации».")
        if not m.document.file_size or m.document.file_size > 400000:
            return self.send("Файл должен быть от 1 до 400 000 байт.")
        try:
            file = self.bot.get_file(m.document.file_id)
            m.text = self.bot.download_file(file.file_path).decode("utf-8-sig")
        except Exception:
            return self.send("Не удалось прочитать файл. Используйте CSV в UTF-8.")
        self.message(m)

    def message(self, m):
        pending = self.pending
        self.pending = self.draft = None
        if not pending or m.text.startswith("/") or pending[2] < monotonic():
            section = {
                "/pause": "off",
                "/orders": "orders",
                "/stock": "stock",
                "/profit": "finance",
                "/uploads": "uploads",
                "/alerts": "notices",
            }.get(m.text.strip().lower(), "home")
            return self.send(*self.page(section))
        kind, target, _ = pending
        token = token_hex(8)
        kb = InlineKeyboardMarkup()
        if kind in ("upfind", "upnew"):
            try:
                text, payload = uploads_ui.preview(self, kind, target, m.text, kb)
            except ValueError as exc:
                self.pending = pending
                return self.send(
                    escape(str(exc)) + " Исправьте данные и пришлите снова."
                )
            if payload is None:
                return self.send(text, kb)
        elif kind == "pricing":
            parts = [x.strip().replace(",", ".") for x in m.text.split(";")]
            try:
                if (
                    len(parts) != 3
                    or parts[2].upper() not in ("RUB", "USD", "EUR")
                    or finance.cents(parts[0]) > 10000
                ):
                    raise ValueError
                cost = finance.cents(parts[1])
            except (ArithmeticError, ValueError):
                self.pending = pending
                return self.send("Пример · 5;40;RUB")
            payload = {
                "fee_percent": finance.cents(parts[0]) / 100,
                "unit_cost": cost / 100,
                "cost_currency": parts[2].upper(),
            }
            text = f"Склад {target} · комиссия {payload['fee_percent']}% · закупка {finance.money(cost)} {payload['cost_currency']} за единицу. Только для следующих продаж."
        elif kind == "expenses":
            price, currency = self.db.rows(
                "SELECT price,currency FROM sales WHERE id=?", target
            )[0]
            try:
                payload = finance.parse_adjustment(m.text, price)
            except ValueError as exc:
                self.pending = pending
                return self.send(str(exc))
            fee, cost, refund = payload
            text = f"<b>Расчёт #{escape(target)}</b> · {escape(currency)}\nКомиссия {finance.money(fee)} · закупка {finance.money(cost)} · возврат {finance.money(refund)}\nПрибыль {finance.money(finance.cents(price) - sum(payload))}"
        elif kind == "add":
            try:
                self.bot.delete_message(self.owner, m.message_id)
            except Exception:
                self.send("Не удалось удалить сообщение с кодами. Удалите его вручную.")
            lines = [s.strip() for s in m.text.splitlines() if s.strip()]
            if not lines or any(len(s) > 500 for s in lines):
                return self.send("Нужны непустые строки до 500 символов.")
            text = f"📦 Склад <b>{target}</b>   ·   строк {len(lines)}\nДубликаты будут пропущены."
            payload = lines
        else:
            if not m.text.strip() or len(m.text) > 1000:
                return self.send("Нужен ответ до 1000 символов.")
            text = f"Ответ для <b>{escape(target.name)}</b>\n\n{escape(m.text)}"
            payload = m.text
        self.draft = (token, kind, target, payload, monotonic() + 300)
        kb.row(btn("Подтвердить", "commit:" + token, "success"), btn("Отмена", "home"))
        self.send(text, kb)

    def callback(self, q):
        self.pending = None
        if not q.data.startswith("commit:"):
            self.draft = None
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
        if action in uploads_ui.ACTIONS:
            return uploads_ui.page(self, action, arg)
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
        if action == "ack":
            db.set("alert_failed", "")
            action = "home"
        if action == "refresh":
            db.set("refresh_catalog", 1)
            return "Обновление запланировано на ближайший цикл.", kb.row(
                btn("‹ Витрина", "lots")
            )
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
            pending_uploads = db.rows(
                "SELECT count(*) FROM uploads WHERE state IN ('queued','probe','verify')"
            )[0][0]
            if pending_uploads:
                text += f"\n<b>{pending_uploads}</b> лотов ждут публикации или сверки"
            text += f"\n\nОбновлено  <code>{stamp(db.get('sync'))}</code> UTC"
            if not db.get("sync"):
                text += (
                    "\n\nПервый шаг · дождитесь связи с FunPay, затем откройте «Лоты»."
                )
            elif not catalog.products(self.c, db) and not run:
                text += "\n\nНастройка · откройте «Лоты», чтобы привязать первый склад."
            if db.get("error"):
                text += "\n⚠️ FunPay недоступен. Проверьте авторизацию и сеть."
            if db.get("alert_failed"):
                text += "\n⚠️ Сбой уведомления " + stamp(db.get("alert_failed"))
                row(btn("Отметить сбой прочитанным", "ack"))
            row(
                btn(f"🔎 Проверить · {needs}", "attention", "primary"),
                btn("🧾 Заказы", "orders"),
            )
            row(btn("📦 Склад", "stock"), btn("↗ Лоты", "lots"))
            row(btn("🤖 Автоответы", "automation"), btn("📤 Публикации", "uploads"))
            row(btn("🔔 Уведомления", "notices"), btn("💰 Финансы", "finance"))
            row(btn("📊 Отчёт", "stats"), btn("🔌 Панели", "panels"))
            row(
                btn(f"💬 Входящие · {len(self.inbox.chats)}", "inbox"),
                btn("⚙ Система", "status"),
            )
            row(
                btn("Пауза", "off", "danger")
                if run
                else btn("Запустить", "confirm", "success"),
                btn("↻ Обновить", "home"),
            )
            return text, kb
        if action == "confirm":
            text = "<b>Запустить автоматизацию?</b>\nБот обработает очередь, включая продажи за время паузы. Возможны списания у поставщиков. Сначала проверьте заказы."
            if db.get("publish") == "1":
                text += "\n📤 Возобновится публикация лотов."
            if (
                self.c.get("payout", {}).get("mode") == "live"
                and db.get("payout_pause") != "1"
            ):
                text += "\n⚠️ Включён реальный вывод средств по расписанию."
            if db.get("ai") == "1":
                text += "\n🤖 Разрешены платные запросы ИИ."
            row(btn("Включить", "on", "success"))
        elif action in ("notices", "alerton", "alertoff"):
            if arg in notices.TOPICS and action in ("alerton", "alertoff"):
                db.set("notice:" + arg, int(action == "alerton"))
            text = (
                "<b>🔔 Уведомления</b>\nИсключения включены по умолчанию. Превью чатов требуют включённых входящих.\nОжидают отправки · "
                + str(db.rows("SELECT count(*) FROM notices")[0][0])
            )
            for topic, label in notices.TOPICS.items():
                active = notices.enabled(db, topic)
                row(
                    btn(
                        ("🟢 " if active else "⚪ ") + label,
                        ("alertoff:" if active else "alerton:") + topic,
                    )
                )
        elif action == "finance":
            days, offset = map(int, (arg or "7:0").split(":"))
            text, missing, more = finance.profit(db, days, offset)
            row(
                *(
                    btn(label, f"finance:{n}:0", "primary" if days == n else None)
                    for n, label in [(1, "Сегодня"), (7, "7 дней"), (30, "30 дней")]
                )
            )
            for r in missing[:4]:
                row(btn("Уточнить расходы #" + r[0], "expenses:" + r[0]))
            if offset:
                row(btn("‹ Назад", f"finance:{days}:{offset - 6}"))
            if more:
                row(btn("Дальше ›", f"finance:{days}:{offset + 6}"))
            row(btn("Вывод средств", "payout"))
        elif action in ("payout", "freeze"):
            if action == "freeze":
                db.set("payout_pause", 1)
            text = payout.show(self.c.get("payout"), db)
            if self.c.get("payout") and db.get("payout_pause") != "1":
                row(btn("Заблокировать вывод", "freeze", "danger"))
            row(btn("‹ Финансы", "finance"))
        elif action == "expenses":
            r = db.rows(
                "SELECT price,currency FROM sales WHERE id=? AND state IN ('done','manual')",
                arg,
            )[0]
            self.pending = ("expenses", arg, monotonic() + 300)
            text = f"<b>Заказ #{escape(arg)}</b> · {r['price']} {escape(r['currency'])}\nВведите три суммы за весь заказ в валюте продажи.\n<code>комиссия;закупка;возврат</code>\nПример <code>5;40;0</code>"
            row(btn("‹ Заказ", "sale:" + arg))
        elif action in ("automation", "enable", "disable"):
            options = {
                "commands": "Команды и ключевые слова",
                "guard": "Коды активной аренды KOSell",
                "ai": "ИИ-консультант",
                "reviews": "Ответы на отзывы",
            }
            if action != "automation" and arg in options:
                if action == "enable" and (
                    arg == "guard"
                    and "kosell" not in self.c["panels"]
                    or arg == "ai"
                    and not self.c.get("assistant")
                ):
                    return (
                        "Сначала укажите ключ поставщика в config.toml на VPS.",
                        kb.row(btn("‹ Назад", "automation")),
                    )
                if arg != "reviews" and action == "enable" and db.get("inbox") != "1":
                    return "Для ответов покупателям включите входящие.", kb.row(
                        btn("Входящие", "inbox")
                    )
                db.set(arg, int(action == "enable"))
            text = "<b>Автоответы</b>\nДействуют при запущенной автоматизации. Для чата нужны входящие.\n\n!помощь · !статус · !оператор\n!код НОМЕР · только покупателю активной аренды\n\nИИ передаёт вопрос и сведения о товаре в OpenAI. Платные запросы по вашему API-ключу.\nОтзывы · по умолчанию отвечаем на 4–5 ★."
            if self.c.get("assistant"):
                ai = self.c["assistant"]
                ready = sum(
                    int(db.get(support.key_tag(key), 0)) <= now() for key in ai["keys"]
                )
                used = db.get("ai:" + datetime.now(UTC).date().isoformat(), 0)
                text += f"\n\nКлючей доступно · {ready}/{len(ai['keys'])}\nЗапросов за сутки · {used}/{ai.get('daily_limit', 50)}"
                if int(db.get("ai_after", 0)) > now():
                    text += "\nПауза API до " + stamp(db.get("ai_after")) + " UTC"
            for k, label in options.items():
                active = db.get(k) == "1"
                row(
                    btn(
                        ("🟢 " if active else "⚪ ") + label,
                        ("disable:" if active else "enable:") + k,
                    )
                )
            for status, n in db.rows(
                "SELECT result,count(*) FROM feedback WHERE result IN ('sent','manual','check') GROUP BY result"
            ):
                text += (
                    "\n"
                    + {
                        "sent": "Ответов",
                        "manual": "Передано продавцу",
                        "check": "Проверить отправку",
                    }[status]
                    + f" · {n}"
                )
        elif action == "status":
            text = f"<b>Система</b>   /   UTC\nFunPay ID  ·  {db.get('account', '—')}\nИнтервал  ·  {self.c['interval']} с\nЗаказы  ·  {stamp(db.get('sync'))}\nВитрина  ·  {stamp(db.get('catalog'))}\nЧаты  ·  {stamp(db.get('inbox_sync'))}"
            for name in ("error", "catalog_error", "inbox_error", "review_error"):
                if db.get(name):
                    text += f"\n⚠️ {name}  ·  {escape(db.get(name))}"
            text += f"\nЗапросов FunPay с начала часа · {db.get('calls:' + str(now() // 3600), 0)}"
            if int(db.get("fp_after", 0)) > now():
                text += "\nПауза FunPay до " + stamp(db.get("fp_after")) + " UTC"
            row(btn("↻ Обновить", "status"))
        elif action == "inbox":
            text = "<b>💬 Входящие</b>\nПоследние непрочитанные сообщения из личных чатов. Превью до 250 символов."
            if db.get("inbox") == "1":
                row(btn("Выключить уведомления и ответы", "mute"))
                for msg in list(self.inbox.chats.values())[:20]:
                    row(btn(f"{msg.name}  ·  {msg.text[:25]}", "chat:" + msg.key))
            else:
                text += "\nПри включении текст сообщений будет передаваться в Telegram."
                row(btn("Включить входящие", "listen", "primary"))
        elif action in ("listen", "mute"):
            db.set("inbox", int(action == "listen"))
            if action == "mute":
                self.inbox.chats = {}
            return self.page("inbox")
        elif action in ("chat", "reply"):
            msg = self.inbox.chats.get(arg)
            if not msg:
                return "Диалог изменился. Откройте свежую переписку.", kb.row(
                    btn("Входящие", "inbox")
                )
            text = msg.html
            row(
                InlineKeyboardButton(
                    "Открыть чат ↗", url=f"https://funpay.com/chat/?node={msg.chat}"
                )
            )
            if db.get("run") != "1":
                text += "\n\nОтветы на паузе."
            elif action == "reply":
                self.pending = ("reply", msg, monotonic() + 300)
                text += "\n\nНапишите ответ. Перед отправкой покажу черновик."
            else:
                row(btn("Ответить", "reply:" + arg, "primary"))
            row(btn("‹ Входящие", "inbox"))
        elif action == "commit":
            draft = self.draft
            self.draft = None
            if not draft or draft[0] != arg or draft[-1] < monotonic():
                return "Черновик закрыт или устарел.", kb.row(btn("В меню", "home"))
            _, kind, target, payload, deadline = draft
            if kind == "upnew":
                section, template, currency = target
                added = publishing.enqueue(db, section, template, payload, currency)
                text = f"В очереди новых лотов · {added}. Пропущено повторов · {len(payload) - added}."
                row(btn("Открыть очередь", "uploads", "primary"))
            elif kind == "pricing":
                db.set("pricing:" + target, json.dumps(payload))
                return self.page("stock")
            elif kind == "expenses":
                finance.adjust(db, target, payload)
                return self.page("sale:" + target)
            elif kind == "add":
                added = db.add(target, payload)
                text = f"📦 <b>{target}</b>   ·   +{added}   ·   доступно {db.count(target)}"
                row(btn("‹ Склад", "stock"))
            elif db.get("run") != "1" or self.inbox.chats.get(target.key) != target:
                text = "Переписка изменилась или бот на паузе. Ответ отменён."
            else:
                self.inbox.queue.put_nowait((target, payload, deadline))
                text = "Ответ в очереди до ближайшей проверки переписки."
        elif action in ("lot", "raise", "lower", "bind", "hide"):
            lot = catalog.find(db, arg)
            if not lot:
                return "Витрина изменилась. Выберите лот заново.", kb.row(
                    btn("‹ Витрина", "lots")
                )
            game = lot["game"]
            if action in ("raise", "lower"):
                db.set(f"raise:{game}", int(action == "raise"))
            if action in ("bind", "hide"):
                sku = catalog.bind(self.c, db, arg, action == "hide")
                if not sku:
                    return (
                        "Нужны пауза, уникальное название и свободная привязка.",
                        kb.row(btn("‹ Витрина", "lots")),
                    )
                text = f"<b>Склад {sku} создан</b>\nЗагрузите коды до включения автоматизации."
                row(btn("＋ Пополнить", "add:" + sku, "success"))
            else:
                text = f"<b>{escape(lot['title'][:240])}</b>\n{escape(lot['name'])}   ·   {escape(lot['price'])}\nИгра {game}   /   раздел {lot['section']}   /   лот {lot['id']}"
                row(
                    InlineKeyboardButton(
                        "Открыть на FunPay ↗",
                        url=f"https://funpay.com/lots/offer?id={lot['id']}",
                    )
                )
                row(btn("Создать по шаблону", f"upnew:{lot['section']}:{lot['id']}"))
                if game in catalog.categories(self.c, db):
                    row(btn("Отключить поднятие игры", "lower:" + arg))
                else:
                    row(btn("Поднимать все лоты игры", "raise:" + arg, "primary"))
                if catalog.eligible(self.c, db, lot):
                    if db.get("run") == "1":
                        text += "\n\nДля привязки склада поставьте бота на паузу."
                    else:
                        text += "\n\nСклад выдаёт один код за единицу по совпадению раздела и названия. С автоскрытием бот уберёт пустой лот и вернёт после пополнения."
                        row(btn("Привязать склад", "bind:" + arg))
                        row(btn("Привязать с автоскрытием", "hide:" + arg))
                elif lot["auto"]:
                    text += "\n\nВстроенная выдача FunPay включена."
                else:
                    text += "\n\nПривязка уже существует или название не уникально."
            row(btn("‹ Витрина", "lots"))
        elif action in ("detach", "remove"):
            if action == "detach":
                text = f"Снять привязку {escape(arg)}? История сохранится."
                row(btn("Настроить расходы", "pricing:" + arg))
                row(btn("Снять привязку", "remove:" + arg, "danger"))
            else:
                text = (
                    "Привязка снята."
                    if catalog.unbind(db, arg)
                    else "Нужны пауза, пустой склад и отсутствие автоскрытия лота."
                )
            row(btn("‹ Склад", "stock"))
        elif action in ("orders", "attention", "stock", "lots"):
            offset = int(arg or 0)
            if action == "stock":
                items = list(catalog.products(self.c, db).items())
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
                items = catalog.listings(db)
                text = f"<b>↗  Витрина FunPay</b>   ·   {len(items)}\n{stamp(db.get('catalog'))} UTC\nВыберите лот для привязки склада и поднятия."
                if db.get("catalog_error"):
                    text += "\n⚠️ Не удалось обновить витрину."
                for lot in items[offset : offset + 7]:
                    row(
                        btn(
                            f"{lot['price']}  ·  {lot['title'][:32]}",
                            "lot:" + lot["key"],
                        )
                    )
                row(btn("Поднятия", "boost"), btn("↻ Обновить", "refresh"))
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
            for game in catalog.categories(self.c, db)[:40]:
                r = db.rows("SELECT * FROM boosts WHERE game=?", game)
                text += f"\n{game}  ·  " + (
                    r[0]["note"] + " → " + stamp(r[0]["due"]) if r else "В планах"
                )
            if not catalog.categories(self.c, db):
                text += "\nВыберите игру через раздел «Лоты»."
        elif action == "panels":
            text = "<b>🔌  Поставщики</b>\nБаланс по запросу"
            if not self.c["panels"]:
                text += "\nДобавьте ключи поставщиков в config.toml на VPS."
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
            days = int(arg or 7)
            text = report_text(db, days)
            row(
                *(
                    btn(label, f"stats:{d}", "primary" if days == d else None)
                    for d, label in ((1, "Сегодня"), (7, "7 дней"), (30, "30 дней"))
                )
            )
        elif action == "pricing":
            p = catalog.products(self.c, db)[arg]
            if not p.get("source"):
                raise ValueError
            self.pending = ("pricing", arg, monotonic() + 300)
            text = f"<b>{escape(arg)} · Расходы</b>\nПроцент комиссии, закупка за единицу и валюта. Например <code>5;40;RUB</code>. Если продажа уже за вычетом комиссии, введите 0 первым числом."
            row(btn("‹ Склад", "stock"))
        elif action == "add":
            p = catalog.products(self.c, db)[arg]
            if "panel" in p:
                raise ValueError
            if p.get("source"):
                row(btn("Настроить расходы", "pricing:" + arg))
                row(btn("Снять привязку", "detach:" + arg))
            self.pending = ("add", arg, monotonic() + 300)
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
            text = f"<b>#{escape(arg)}   ·   {LABELS[r['state']]}</b>\n{escape((r['title'] or 'Без названия')[:300])}\n\n{r['price']} {escape(r['currency'])}   ·   {stamp(r['created'])} UTC\n{escape(r['note'])}"
            if r["external"]:
                text += (
                    f"\nПоставщик · {escape(r['provider'])} #{escape(r['external'])}"
                )
            if r["sku"] and not r["provider"]:
                n = db.count(r["sku"])
                text += f"\n{r['sku']} · осталось {n}"
                if n <= catalog.products(self.c, db).get(r["sku"], {}).get("low", 3):
                    text += " 🟠"
            row(
                InlineKeyboardButton(
                    "Открыть в FunPay ↗", url=f"https://funpay.com/orders/{arg}/"
                )
            )
            if r["state"] in ("done", "manual"):
                amounts = db.rows(
                    "SELECT gross,fee,cost,refund FROM ledger WHERE oid=?", arg
                )
                if amounts:
                    gross, fee, cost, refund = amounts[0]
                    text += f"\nКомиссия {finance.money(fee)} · закупка {finance.money(cost)} · возврат {finance.money(refund)}"
                    if None not in (fee, cost, refund):
                        text += (
                            f"\nПрибыль {finance.money(gross - fee - cost - refund)}"
                        )
                row(btn("Уточнить расходы", "expenses:" + arg))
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
