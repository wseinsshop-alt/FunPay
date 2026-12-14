import json
import re
from datetime import datetime
from html import escape
from pathlib import Path
from secrets import token_hex
from time import monotonic

from telebot.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputProfilePhotoStatic,
)

import catalog
import chat_bot
import finance
import kosell
import notices
import payout
import publishing
import supplier
import support
import uploads_ui
from inbox import Inbox
from shop import api, now
from shop_time import MSK, OFFSET, midnight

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
        datetime.fromtimestamp(int(t), MSK).strftime("%d.%m · %H:%M")
        if t
        else "нет данных"
    )


def allowed(owner, chat, user):
    return chat.type == "private" and chat.id == user.id == owner


def report_text(db, days):
    if days not in (1, 7, 30):
        raise ValueError
    clock = now()
    today = (clock + OFFSET) // 86400
    first = today - days + 1
    since = midnight(clock, days)
    lines = [f"<b>📊  Выдачи   /   {stamp(since)[:5]} — {stamp(clock)[:5]} МСК</b>"]
    counts = dict(
        db.rows(
            "SELECT (created+?)/86400,count(*) FROM sales WHERE state='done' AND created>=? GROUP BY 1",
            OFFSET,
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
        "SELECT currency,count(*),sum(price) FROM sales WHERE state='done' AND created>=? GROUP BY currency ORDER BY currency!='RUB',currency",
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
    def __init__(self, c, db, bot, chat_only=False):
        self.chat_only = chat_only
        self.launch = None
        self.c, self.db, self.bot, self.owner = c, db, bot, c["owner"]
        self.relay = None if chat_only else chat_bot.Relay(self)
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
        relay = getattr(self, "relay", None)
        if relay and relay.path.exists():
            if relay.ui and (not key or notices.enabled(self.db, "chat")):
                try:
                    kb = InlineKeyboardMarkup()
                    if key:
                        kb.row(btn("Ответить", "reply:" + key, "primary"))
                    kb.row(btn("Все чаты", "inbox"))
                    relay.ui.send(text, kb)
                except Exception:
                    self.db.alert(
                        "issues",
                        "⚠️ Проверьте переписку в FunPay. Чат-бот недоступен.",
                        "inbox",
                    )
            return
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
        if chat_bot.TOKEN.search(m.text) or (
            pending and pending[0] == "chatconnect" and not m.text.startswith("/")
        ):
            try:
                self.bot.delete_message(self.owner, m.message_id)
            except Exception:
                return self.send(
                    "Не удалось удалить сообщение. Удалите его вручную и замените токен в BotFather."
                )
            if (
                not self.relay
                or not pending
                or pending[0] != "chatconnect"
                or pending[2] < monotonic()
            ):
                return self.send(
                    "Токен не использован. Для подключения откройте «Входящие» в основном боте."
                )
            try:
                self.relay.connect(m.text.strip())
            except Exception:
                return self.send(
                    "Не удалось подключить отдельного бота. Проверьте токен, отсутствие webhook и нажмите /start в новом боте."
                )
            return self.send(*self.page("inbox"))
        if not pending or m.text.startswith("/") or pending[2] < monotonic():
            section = {
                "/pause": "off",
                "/help": "help",
                "/settings": "settings",
                "/orders": "orders",
                "/check": "check",
                "/stock": "stock",
                "/profit": "finance",
                "/uploads": "uploads",
                "/alerts": "notices",
            }.get(m.text.strip().lower(), "home")
            return self.send(*self.page(section))
        kind, target, _ = pending
        token = token_hex(8)
        kb = InlineKeyboardMarkup()
        if kind in ("upfind", "upnew", "upai", "uppreset"):
            if kind == "upai":
                self.send("✨ Готовлю тексты. Пока ничего не публикую.")
            try:
                text, payload = uploads_ui.preview(self, kind, target, m.text, kb)
            except ValueError as exc:
                self.pending = pending
                return self.send(
                    escape(str(exc)) + " Исправьте данные и пришлите снова."
                )
            if payload is None:
                return self.send(text, kb)
        elif kind == "floor":
            match = re.fullmatch(
                r"([0-9]{1,9}(?:[.,][0-9]{1,2})?)\s+([A-Z]{3})", m.text.strip().upper()
            )
            if not match or not (value := finance.cents(match[1].replace(",", "."))):
                self.pending = pending
                return self.send(
                    "Укажите положительную сумму и валюту кошелька, например 500 RUB."
                )
            payload = (value, match[2])
            text = f"<b>{escape(target)}</b> · оставить на балансе {finance.money(value)} {match[2]}? Другие валюты этой панели потребуют ручной проверки."
        elif kind == "pricing":
            parts = [x.strip().replace(",", ".") for x in m.text.split(";")]
            if len(parts) == 2:
                parts.append("RUB")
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
                self.pending = pending
                return self.send(
                    "Пришлите коды ещё раз. Один код на строку, до 500 символов."
                )
            text = f"📦 Склад <b>{target}</b>   ·   строк {len(lines)}\nДубликаты будут пропущены."
            payload = lines
        else:
            if not m.text.strip() or len(m.text) > 1000:
                self.pending = pending
                return self.send(
                    "Сократите ответ до 1000 символов и отправьте ещё раз."
                )
            text = f"Ответ для <b>{escape(target.name)}</b>\n\n{escape(m.text)}"
            payload = m.text
        if kind == "uppreset":
            kb.row(
                btn(
                    "Изменить исходные данные",
                    f"uppreset:{target[3]}:{target[0]}:{target[1]}",
                )
            )
            target = target[:3]
            kind = "upnew"
        if kind == "upai":
            kind = "upnew"
            kb.row(btn("Изменить исходные данные", f"upai:{target[0]}:{target[1]}"))
        self.draft = (token, kind, target, payload, monotonic() + 300)
        label = {
            "floor": "Включить лимит",
            "reply": "Отправить",
            "add": "Пополнить",
            "upnew": "В очередь",
            "expenses": "Сохранить",
            "pricing": "Сохранить",
        }[kind]
        kb.row(btn(label, "commit:" + token, "success"), btn("Отмена", "home"))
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

    def home(self):
        db = self.db
        kb = InlineKeyboardMarkup()
        row = kb.row
        running = db.get("run") == "1"
        sync = db.get("sync")
        clock = now()
        until = int(db.get("fp_after", 0))
        stale = not sync or clock - int(sync) > 3 * self.c["interval"]
        counts = dict(db.rows("SELECT state,count(*) FROM sales GROUP BY state"))
        needs = sum(counts.get(k, 0) for k in ("review", "unknown", "empty"))
        today = db.rows(
            "SELECT currency,count(*),sum(price) FROM sales WHERE state='done' AND created>=? GROUP BY currency ORDER BY currency!='RUB',currency",
            midnight(clock),
        )
        sales = "\n".join(
            f"<b>{total:,.2f} {escape(cur)}</b>".replace(",", " ")
            for cur, _, total in today
        )
        mode = "🟢 Работает" if running else "⏸ На паузе"
        if running and (stale or db.get("error") or until > clock):
            mode = "🟠 Ждём FunPay"
        lines = [f"<b>◆  PULSE</b>   ·   {mode}"]
        if needs:
            lines.append(f"⚠️ <b>Требуют проверки · {needs}</b>")
            row(btn(f"🔎 Проверить заказы · {needs}", "attention", "primary"))
        lines.extend(
            [
                "",
                "<b>Сегодня · МСК</b>",
                f"Выдано заказов · {sum(n for _, n, _ in today)}",
                f"Выручка · {sales}" if sales else "Выручка · —",
                "",
                "<b>Сейчас</b>",
                f"В очереди · {counts.get('new', 0)}   /   У поставщика · {counts.get('panel', 0)}",
            ]
        )
        if counts.get("sending"):
            lines.append(f"Идёт выдача · {counts['sending']}")
        uploads = db.rows(
            "SELECT count(*) FROM uploads WHERE state IN ('queued','probe','verify')"
        )[0][0]
        if uploads:
            lines.append(f"Лотов на публикации и сверке · {uploads}")
        lines.append("")
        if until > clock:
            lines.append(
                f"⏳ Запросы приостановлены до {stamp(until)} МСК. Продолжу автоматически."
            )
            row(btn("Проверить связь", "status"))
        elif db.get("error") or stale and sync:
            lines.append("⚠️ Данные устарели. Проверьте подключение к FunPay.")
            row(btn("Диагностика", "status", "primary"))
        elif not sync:
            lines.append(
                "Подключаюсь к FunPay. Заказы, оплаченные до подключения, нужно проверить вручную."
            )
            row(btn("Состояние подключения", "status"))
        else:
            lines.append(f"Синхронизация · {stamp(sync)} МСК")
            if not running and not catalog.products(self.c, db):
                lines.append("Для автовыдачи выберите лот и привяжите склад.")
        if db.get("alert_failed"):
            lines.append(
                "⚠️ Сбой уведомления · " + stamp(db.get("alert_failed")) + " МСК"
            )
            row(btn("Отметить сбой прочитанным", "ack"))
        if not running:
            row(btn("Проверить магазин", "check"))
        unread = len(self.inbox.chats)
        row(
            btn("🧾 Заказы", "orders"),
            btn("💬 Входящие" + (f" · {unread}" if unread else ""), "inbox"),
        )
        row(btn("📦 Склад", "stock"), btn("↗ Лоты", "lots"))
        row(btn("💰 Финансы", "finance"), btn("📤 Публикации", "uploads"))
        row(btn("⚙ Настройки", "settings"), btn("❔ Помощь", "help"))
        row(
            btn("Ⅱ Пауза", "off", "danger")
            if running
            else btn("Запустить", "confirm", "success"),
            btn("↻ Обновить", "home"),
        )
        return "\n".join(lines), kb

    def checkup(self, kb):
        """Read the latest shop snapshot locally. No catalog refresh or provider calls."""
        db = self.db
        products = catalog.products(self.c, db)
        sync = int(db.get("sync", 0))
        clock = now()
        until = int(db.get("fp_after", 0))
        health = bool(
            sync
            and clock - sync <= 3 * self.c["interval"]
            and not db.get("error")
            and until <= clock
        )
        rows = dict(db.rows("SELECT state,count(*) FROM sales GROUP BY state"))
        available = dict(
            db.rows("SELECT sku,count(*) FROM stock WHERE sale IS NULL GROUP BY sku")
        )
        stock = {k: p for k, p in products.items() if not p.get("panel")}
        empty = [k for k in stock if not available.get(k)]
        low = [
            k for k, p in stock.items() if 0 < available.get(k, 0) <= p.get("low", 3)
        ]
        offers = {}
        for lot in catalog.listings(db):
            offers.setdefault((lot["section"], lot["title"]), []).append(lot)
        missing = []
        for sku, p in products.items():
            if not p.get("source") or db.get(f"hidden:{p['source']}") == sku:
                continue
            hits = offers.get((p["section"], p["title"]), [])
            if len(hits) != 1 or hits[0]["id"] != p["source"] or hits[0]["auto"]:
                missing.append(sku)
        needed = sum(rows.get(k, 0) for k in ("empty", "review", "unknown"))
        text = ["<b>◆  Проверка магазина</b>"]
        if until > clock:
            text.append(f"⏳ Запросы на паузе до {stamp(until)} МСК")
        elif not sync and not db.get("error"):
            text.append("⚪ Первая синхронизация ещё не завершена.")
        elif not health:
            text.append("⚠️ Проверьте подключение к FunPay.")
        else:
            text.append("🟢 Данные заказов актуальны")
        if sync:
            text.append(f"Синхронизация · {stamp(sync)} МСК")
        if not health:
            kb.row(btn("Система", "status"))
        text.extend(
            [
                "",
                "<b>Заказы</b>",
                f"В очереди · {rows.get('new', 0)}   /   Проверить · {needed}",
            ]
        )
        if needed:
            kb.row(btn(f"Разобрать заказы · {needed}", "attention", "primary"))
        if rows.get("unknown"):
            text.append(
                f"⚠️ Без подтверждения выдачи · {rows['unknown']}. Сверьте чаты и списания."
            )
        text.extend(["", f"<b>Склад</b>   ·   Позиций {len(stock)}"])
        if not products:
            text.append("Нет правил выдачи. Откройте лот и привяжите склад.")
            kb.row(btn("Выбрать лот", "lots"))
        if stock:
            text.append(f"Пусто · {len(empty)}   /   Мало · {len(low)}")
        for sku in (empty + low)[:3]:
            title = " ".join(stock[sku]["title"].split())
            kb.row(btn(f"{available.get(sku, 0)} шт. · {title[:28]}", "item:" + sku))
        if missing or (
            any(p.get("source") for p in stock.values())
            and (db.get("catalog_error") or now() - int(db.get("catalog", 0)) > 7200)
        ):
            text.append(
                "⚠️ Сверьте витрину и привязки"
                + (" · " + escape(", ".join(missing[:5])) if missing else "")
            )
            kb.row(btn("Витрина", "lots"))
        blocked = db.rows("SELECT count(*) FROM uploads WHERE state='blocked'")[0][0]
        if blocked:
            text.extend(["", f"⚠️ <b>Публикации</b>   ·   Заблокировано {blocked}"])
            kb.row(btn(f"Проблемные публикации · {blocked}", "uploads"))
        text.extend(
            ["", f"<b>Поставщики</b>   /   Правил · {len(products) - len(stock)}"]
        )
        if self.c["panels"]:
            limits = sum(int(db.get("floor:" + key, 0)) > 0 for key in self.c["panels"])
            text.append(f"Лимиты остатка · {limits} из {len(self.c['panels'])} панелей")
            kb.row(btn("Лимиты и балансы", "panels"))
        text.append(
            "\n<i>По сохранённым данным. Балансы и доступность API здесь не проверяются.</i>"
        )
        kb.row(btn("↻ Проверить", "check"), btn("⌂ Главное меню", "home"))
        return "\n".join(text), kb

    def page(self, key):
        kb = InlineKeyboardMarkup()
        row = kb.row
        action, _, arg = key.partition(":")
        db = self.db
        if self.chat_only and action not in ("chat", "reply", "commit", "inbox"):
            action = "inbox"
        if self.chat_only and db.get("inbox") != "1":
            return "Входящие выключены. Включите их в основном боте.", kb.row(
                btn("Обновить", "inbox")
            )
        if (
            not self.chat_only
            and action in ("chat", "reply")
            and self.relay.path.exists()
        ):
            action = "inbox"
        if action == "chatconnect":
            self.pending = ("chatconnect", None, monotonic() + 300)
            return (
                "<b>Отдельный бот для чатов</b>\n\n1. Создайте нового бота в @BotFather через /newbot.\n2. Откройте его и нажмите /start.\n3. Пришлите сюда только его токен в течение 5 минут.\n\nСообщение пройдёт через Telegram. Удалю его и сохраню токен на VPS. Включатся входящие и превью. Доступ только у владельца.",
                kb.row(btn("Отмена", "inbox")),
            )
        if action == "chatremove":
            return (
                "Отключить бота и удалить его токен с VPS? Превью будут выключены. Для удаления самого бота используйте @BotFather.",
                kb.row(
                    btn("Отключить", "chatforget", "danger"), btn("Отмена", "inbox")
                ),
            )
        if action == "chatforget":
            self.relay.remove()
            action = "inbox"
        if action in uploads_ui.ACTIONS:
            return uploads_ui.page(self, action, arg)
        if action in ("on", "off"):
            launch, self.launch = self.launch, None
            if action == "on" and (
                not launch or launch[0] != arg or launch[1] < monotonic()
            ):
                return "Подтверждение устарело. Сверьте очередь повторно.", kb.row(
                    btn("Проверить запуск", "confirm"), btn("В меню", "home")
                )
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
            return self.home()
        if action == "check":
            return self.checkup(kb)
        if action == "settings":
            text = "<b>⚙ Настройки магазина</b>\nВыберите, как отвечать покупателям и о чём сообщать вам."
            row(btn("🤖 Автоответы", "automation"), btn("🔔 Уведомления", "notices"))
            row(btn("🔌 Панели", "panels"), btn("🛠 Система", "status"))
            row(btn("Проверить магазин", "check", "primary"))
            row(btn("Поднятие лотов", "boost"))
            row(btn("◆ Оформить бота", "brand"))
        elif action == "brand":
            text = "<b>◆  Pulse · FunPay</b>\n\nЗаменить имя бота, аватар и описания профиля? Их увидят все пользователи. Адрес @username сохранится.\n\n<i>Заказы, склад и прибыль вашего магазина FunPay в Telegram.</i>"
            row(
                btn("Применить Pulse", "applybrand", "primary"),
                btn("Отмена", "settings"),
            )
        elif action == "applybrand":
            try:
                with (Path(__file__).parent / "docs" / "avatar.jpg").open(
                    "rb"
                ) as photo:
                    self.bot.set_my_profile_photo(InputProfilePhotoStatic(photo))
                self.bot.set_my_name("Pulse · FunPay")
                self.bot.set_my_short_description(
                    "Заказы, склад и прибыль вашего магазина FunPay в Telegram."
                )
                self.bot.set_my_description(
                    "◆  Pulse для FunPay\n\nУправляйте выдачей, следите за остатками и публикуйте лоты из Telegram.\n\nДоступ открыт только владельцу магазина. Нажмите «Запустить», чтобы открыть панель."
                )
                text = "✓ Профиль Pulse обновлён."
            except Exception:
                text = "Telegram не подтвердил все изменения. Проверьте профиль перед повтором."
            row(btn("‹ Настройки", "settings"))
        elif action == "help":
            text = (
                "<b>◆  Первая продажа</b>\n\n"
                "<b>1. Проверьте магазин</b>\nСверьте ID в «Системе». Уже оплаченные при первом подключении заказы обработайте вручную.\n\n"
                "<b>2. Подготовьте товар</b>\nНа паузе выберите «Лоты» → лот → «Привязать склад». Отключите встроенную выдачу FunPay. Загрузите по одному коду на строку.\n\n"
                "<b>3. Проверьте очередь</b>\nОтметьте выданное вручную. На главной нажмите «Запустить» → «Включить».\n\n"
                "Для срочной остановки отправьте /pause. Уже отправленные запросы могут завершиться."
            )
            row(btn("Проверить магазин", "check", "primary"))
            row(btn("Система", "status"), btn("Лоты", "lots"))
            row(btn("Склад", "stock"), btn("Заказы", "orders"))
        elif action == "confirm":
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
            waiting = db.rows("SELECT count(*) FROM sales WHERE state='new'")[0][0]
            text += f"\n\nОплачено в очереди · {waiting}"
            row(btn("Проверить магазин", "check"))
            self.launch = (token_hex(8), monotonic() + 300)
            row(btn("Включить", "on:" + self.launch[0], "success"))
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
            row(btn("📊 Отчёт по выдачам", "stats"), btn("Вывод средств", "payout"))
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
                used = db.get("ai:" + datetime.now(MSK).date().isoformat(), 0)
                text += f"\n\nКлючей доступно · {ready}/{len(ai['keys'])}\nЗапросов за сутки · {used}/{ai.get('daily_limit', 50)}"
                if int(db.get("ai_after", 0)) > now():
                    text += "\nПауза API до " + stamp(db.get("ai_after")) + " МСК"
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
            text = f"<b>Система</b>   /   МСК\nFunPay ID  ·  {db.get('account', '—')}\nИнтервал  ·  {self.c['interval']} с\nЗаказы  ·  {stamp(db.get('sync'))}\nВитрина  ·  {stamp(db.get('catalog'))}\nЧаты  ·  {stamp(db.get('inbox_sync'))}"
            text += "\nОсновная валюта · ₽ RUB"
            if self.currency and self.currency != "RUB":
                text += f"\n⚠️ В FunPay выбрана {escape(self.currency)}. Публикация идёт в валюте аккаунта."
            for name, label in {
                "error": "Заказы",
                "catalog_error": "Витрина",
                "inbox_error": "Чаты",
                "review_error": "Отзывы",
                "refund_error": "Возвраты",
            }.items():
                if db.get(name):
                    text += f"\n⚠️ {label}  ·  {escape(db.get(name))}"
            text += f"\nЗапросов FunPay с начала часа · {db.get('calls:' + str(now() // 3600), 0)}"
            if int(db.get("fp_after", 0)) > now():
                text += "\nПауза FunPay до " + stamp(db.get("fp_after")) + " МСК"
            row(btn("↻ Обновить", "status"))
        elif action == "inbox":
            text = "<b>💬 Входящие</b>\nПоследние непрочитанные сообщения из личных чатов. Превью до 250 символов."
            if not self.chat_only and self.relay.path.exists():
                text = "<b>💬 Отдельный бот переписки</b>"
                if self.relay.name:
                    row(
                        InlineKeyboardButton(
                            "Открыть @" + self.relay.name,
                            url="https://t.me/" + self.relay.name,
                        )
                    )
                else:
                    text += "\nНе удалось подключиться. Замените токен или перезапустите службу."
                row(
                    btn("Выключить входящие", "mute")
                    if db.get("inbox") == "1"
                    else btn("Включить входящие", "listen")
                )
                row(
                    btn("Заменить токен", "chatconnect"), btn("Отключить", "chatremove")
                )
                return text, kb.row(btn("⌂ Главное меню", "home"))
            if not self.chat_only:
                row(btn("＋ Бот для чатов", "chatconnect", "primary"))
            if db.get("inbox") == "1":
                if not self.inbox.chats:
                    text += "\n\nНепрочитанных диалогов пока нет."
                if not self.chat_only:
                    row(btn("Выключить входящие", "mute"))
                    row(btn("Автоответы", "automation"), btn("Уведомления", "notices"))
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
            if kind == "floor":
                with db.tx() as conn:
                    conn.executemany(
                        "INSERT OR REPLACE INTO meta VALUES (?,?)",
                        [
                            ("floor:" + target, str(payload[0])),
                            ("savedfloor:" + target, str(payload[0])),
                            ("currency:" + target, payload[1]),
                        ],
                    )
                return self.page("limit:" + target)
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
                if db.rows(
                    "SELECT 1 FROM sales WHERE sku=? AND state='empty' LIMIT 1", target
                ):
                    text += (
                        "\nЕсть заказы без товара. Проверьте их и верните в очередь."
                    )
                    row(btn("Проверить заказы", "attention", "primary"))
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
                row(
                    btn("Снять привязку", "remove:" + arg, "danger"),
                    btn("Отмена", "item:" + arg),
                )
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
                text = "<b>📦  Склад</b>\nВыберите товар, чтобы пополнить запас.\n🔴 Нет товара   ·   🟠 Мало   ·   🟢 В наличии"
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
                                f"{'🔴' if not n else '🟠' if n <= p.get('low', 3) else '🟢'} {n} шт. · {p['title'][:24]}{'…' if len(p['title']) > 24 else ''}",
                                "item:" + sku,
                            )
                        )
            elif action == "lots":
                items = catalog.listings(db)
                text = f"<b>↗  Витрина FunPay</b>   ·   {len(items)}\n{stamp(db.get('catalog'))} МСК\nВыберите лот для привязки склада и поднятия."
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
            if not items and not offset:
                text += (
                    "\n\n"
                    + {
                        "stock": "Пока нет товаров. Выберите лот и привяжите его к складу на паузе.",
                        "lots": "Нет доступных лотов. Дождитесь загрузки витрины или создайте объявление.",
                        "orders": "Заказов пока нет. После синхронизации здесь появятся оплаченные сделки.",
                        "attention": "Всё проверено. Сейчас нет заказов, требующих решения.",
                    }[action]
                )
                if action == "stock":
                    row(btn("Выбрать лот", "lots", "primary"))
                if action == "lots":
                    row(btn("Создать лоты", "uploads"))
            if action == "orders" and db.rows(
                "SELECT 1 FROM sales WHERE " + ATTENTION + " LIMIT 1"
            ):
                row(btn("Только требующие проверки", "attention"))
            elif action == "attention":
                row(btn("Все заказы", "orders"))
            nav = []
            if offset:
                nav.append(btn("‹ Назад", f"{action}:{offset - 7}"))
            if len(items) > (7 if action in ("orders", "attention") else offset + 7):
                nav.append(btn("Дальше ›", f"{action}:{offset + 7}"))
            if nav:
                row(*nav)
        elif action == "boost":
            text = "<b>Поднятие лотов</b>   /   МСК"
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
                row(
                    btn(name, "balance:" + name),
                    btn(
                        "Лимит · "
                        + ("вкл" if int(db.get("floor:" + name, 0)) else "выкл"),
                        "limit:" + name,
                    ),
                )
        elif (
            action in ("limit", "limitset", "limitoff", "limiton", "limitask")
            and arg in self.c["panels"]
        ):
            value = int(db.get("savedfloor:" + arg, 0))
            currency = db.get("currency:" + arg)
            if action == "limitoff":
                db.set("floor:" + arg, 0)
            if action == "limiton" and value:
                db.set("floor:" + arg, value)
            active = int(db.get("floor:" + arg, 0))
            text = f"<b>{escape(arg)} · Остаток на панели</b>\nЛимит " + (
                "включён" if active else "выключен"
            )
            if value:
                text += f" · {finance.money(value)} {currency}"
            text += "\n\nЕсли после закупки останется меньше, бот остановит заказ для проверки."
            if action == "limitset":
                text += (
                    "\n\nВведите сумму и валюту кошелька. Пример · <code>500 RUB</code>"
                )
                self.pending = ("floor", arg, monotonic() + 300)
            elif action == "limitask":
                text += "\n\nОтключить проверку остатка для следующих закупок?"
                row(
                    btn("Отключить", "limitoff:" + arg, "danger"),
                    btn("Отмена", "limit:" + arg),
                )
            else:
                row(
                    btn(
                        "Изменить сумму" if value else "Задать лимит",
                        "limitset:" + arg,
                        "primary",
                    )
                )
                if active:
                    row(btn("Отключить лимит", "limitask:" + arg))
                elif value:
                    row(btn("Включить снова", "limiton:" + arg, "success"))
            row(btn("‹ Панели", "panels"))
        elif action == "balance" and arg == "reloadly":
            panel = self.c["panels"][arg]
            wallet = supplier.client(panel)("/accounts/balance")
            text = f"<b>Reloadly · {panel['mode']}</b>\n{escape(str(wallet['balance']))} {escape(wallet['currencyCode'])}"
            row(btn("‹ Панели", "panels"))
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
            row(btn("‹ Финансы", "finance"))
        elif action == "pricing":
            p = catalog.products(self.c, db)[arg]
            if not p.get("source"):
                raise ValueError
            self.pending = ("pricing", arg, monotonic() + 300)
            text = f"<b>{escape(arg)} · Расходы</b>\nКомиссия и закупка в рублях · <code>5;40</code>. Для другой валюты · <code>5;40;USD</code>. Если продажа уже за вычетом комиссии, введите 0 первым числом."
            row(btn("‹ Склад", "stock"))
        elif action in ("item", "add"):
            p = catalog.products(self.c, db).get(arg)
            if not p or "panel" in p:
                return "Товар больше не доступен для пополнения.", kb.row(
                    btn("‹ Склад", "stock")
                )
            text = f"<b>📦 {escape(p['title'][:180])}</b>\n<code>{escape(arg)}</code>   ·   Доступно {db.count(arg)} шт."
            if action == "item":
                text += f"\nПредупредить при остатке {p.get('low', 3)} шт."
                if p.get("source"):
                    text += f"\nЛот #{p['source']}   ·   Автоскрытие " + (
                        "вкл." if p.get("lot") else "выкл."
                    )
                row(btn("＋ Пополнить", "add:" + arg, "primary"))
                if p.get("source"):
                    row(btn("Настроить расходы", "pricing:" + arg))
                    row(btn("Снять привязку", "detach:" + arg))
                row(btn("‹ Склад", "stock"))
            else:
                self.pending = ("add", arg, monotonic() + 300)
                text += "\n\nПришлите коды одним сообщением в течение 5 минут. Один код на строку. Перед сохранением покажу количество. Дубликаты пропущу."
                row(btn("Отмена", "item:" + arg))
        elif action in ("sale", "queue", "manual", "ask"):
            if action == "queue":
                with db.tx() as conn:
                    if conn.execute(
                        "UPDATE sales SET state='new',note='' WHERE id=? AND state IN ('review','empty')",
                        (arg,),
                    ).rowcount:
                        conn.execute("DELETE FROM order_reads WHERE oid=?", (arg,))
            if action == "manual":
                db.rows(
                    "UPDATE sales SET state='manual' WHERE id=? AND state IN ('review','empty','unknown','new')",
                    arg,
                )
            r = db.rows("SELECT * FROM sales WHERE id=?", arg)[0]
            text = f"<b>#{escape(arg)}   ·   {LABELS[r['state']]}</b>\n{escape((r['title'] or 'Без названия')[:300])}\n\n{r['price']} {escape(r['currency'])}   ·   {stamp(r['created'])} МСК\n{escape(r['note'])}"
            hint = {
                "empty": "Пополните запас. Затем откройте заказ и верните его в очередь.",
                "unknown": "Не отправляйте товар повторно. Сначала сверьте чат и списания поставщика. Резерв сохранён.",
                "review": "Сверьте оплату, количество и правило выдачи. Возвращайте в очередь только после исправления.",
                "old": "Заказ уже был оплачен при первом подключении. Проверьте его вручную.",
                "panel": "Заказ передан поставщику. Бот проверит статус автоматически.",
            }.get(r["state"])
            if hint:
                text += "\n\n" + hint
            if action == "ask":
                text += "\n\n<b>Закрыть заказ в боте?</b> Автовыдачи больше не будет. Статус на FunPay не изменится."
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
            if action != "ask" and r["state"] in ("review", "empty"):
                if r["state"] == "empty" and r["sku"]:
                    row(btn("Пополнить запас", "add:" + r["sku"], "primary"))
                row(btn("Вернуть в очередь", "queue:" + arg))
            if r["state"] in ("new", "empty", "review", "unknown"):
                row(
                    btn("Подтверждаю ручное решение", "manual:" + arg, "danger")
                    if action == "ask"
                    else btn("Решено вручную", "ask:" + arg)
                )
            if action == "ask":
                row(btn("Отмена", "sale:" + arg))
            row(btn("‹ Заказы", "orders"))
        else:
            raise ValueError
        if self.chat_only:
            row(btn("↻ Все чаты", "inbox"))
        elif action in (
            "enable",
            "disable",
            "automation",
            "notices",
            "alerton",
            "alertoff",
            "panels",
            "status",
            "boost",
        ):
            row(btn("‹ Настройки", "settings"), btn("⌂ Главное меню", "home"))
        else:
            row(btn("⌂ Главное меню", "home"))
        return text, kb
