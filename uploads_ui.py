"""Owner-only Telegram controls for bulk listing publication."""

from datetime import UTC, datetime
from html import escape
from time import monotonic

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

import publishing as pub
from shop import now

ACTIONS = {
    "uploads",
    "upstart",
    "upstop",
    "upfind",
    "upnew",
    "uprow",
    "upretry",
    "upcancel",
}


def btn(text, key, style=None):
    return InlineKeyboardButton(text, callback_data=key, style=style)


def preview(ui, kind, target, raw, kb):
    if kind == "upfind":
        q = raw.casefold().strip()
        results = [
            (sid, name)
            for sid, name in ui.sections.items()
            if q and (q == str(sid) or q in name.casefold())
        ]
        for sid, name in results[:12]:
            kb.row(btn(f"{sid} · {name[:48]}", f"upnew:{sid}:0"))
        kb.row(btn("Повторить поиск", "upfind"))
        kb.row(btn("‹ Публикации", "uploads"))
        return (
            f"Найдено разделов · {len(results)}. Выберите раздел или уточните запрос.",
            None,
        )
    section, template, currency = target
    items = pub.parse(raw)
    text = f"<b>Проверка партии · {len(items)} шт.</b>\n{escape(ui.sections[section])} · {section}\nШаблон · {template or 'форма раздела'}\nЦены продавца в {currency}"
    for title, price, qty, _ in items[:5]:
        text += f"\n{escape(title)}  ·  {price} × {qty}"
    if len(items) > 5:
        text += f"\nИ ещё {len(items) - 5}…"
    text += "\n\nПосле подтверждения лоты попадут в очередь активных объявлений. При включённой публикации загрузка начнётся автоматически."
    return text, items


def page(ui, action, arg):
    db = ui.db
    kb = InlineKeyboardMarkup()
    row = kb.row
    if action in ("upstart", "upstop"):
        if action == "upstart" and not db.get("account"):
            return "Дождитесь подключения к FunPay.", kb.row(btn("‹ Назад", "uploads"))
        db.set("publish", int(action == "upstart"))
        return page(ui, "uploads", "")
    if action == "uploads":
        offset = int(arg or 0)
        counts = dict(db.rows("SELECT state,count(*) FROM uploads GROUP BY state"))
        active = db.get("publish") == "1"
        mode = (
            "🟢 Работает"
            if pub.running(db)
            else "⏸ Общая пауза"
            if active
            else "⏸ Публикация выключена"
        )
        text = f"<b>↗ Массовая публикация</b>\n{mode}\n"
        for state, n in counts.items():
            text += f"\n{pub.STATES[state]}  ·  {n}"
        if not counts:
            text += "\nВыберите раздел или откройте свой лот и нажмите «Создать по шаблону»."
        if int(db.get("publish_after", 0)) > now():
            text += "\nFunPay запросил паузу. Бот продолжит автоматически."
        row(btn("＋ Выбрать раздел", "upfind", "primary"))
        row(
            btn("Приостановить", "upstop", "danger")
            if active
            else btn("Включить очередь", "upstart", "success"),
            btn("↻ Обновить", f"uploads:{offset}"),
        )
        items = db.rows(
            """SELECT * FROM uploads ORDER BY CASE state WHEN 'blocked' THEN 0
            WHEN 'probe' THEN 1 WHEN 'verify' THEN 2 WHEN 'queued' THEN 3 ELSE 4 END,id DESC LIMIT 8 OFFSET ?""",
            offset,
        )
        for r in items[:7]:
            row(
                btn(
                    f"{pub.STATES[r['state']]} · {r['title'][:28]}",
                    "uprow:" + str(r["id"]),
                )
            )
        nav = []
        if offset:
            nav.append(btn("‹", f"uploads:{offset - 7}"))
        if len(items) > 7:
            nav.append(btn("›", f"uploads:{offset + 7}"))
        if nav:
            row(*nav)
    elif action == "upfind":
        ui.pending = ("upfind", None, monotonic() + 300)
        text = "<b>Поиск раздела</b>\nПришлите ID раздела, часть названия игры или услуги. Если раздел требует особые параметры, выберите существующий лот как шаблон."
    elif action == "upnew":
        section, template = map(int, arg.split(":"))
        if section not in ui.sections or ui.currency not in ("RUB", "USD", "EUR"):
            return "Дождитесь актуального каталога и проверьте валюту.", kb.row(
                btn("‹ Назад", "uploads")
            )
        ui.pending = ("upnew", (section, template, ui.currency), monotonic() + 300)
        text = f"<b>{escape(ui.sections[section])} · {section}</b>\nШаблон · {template or 'форма раздела'}\n\nПришлите текст или CSV в UTF-8 без заголовка. До 500 строк. Цена в {ui.currency}.\n\n<code>Название;Цена;Количество;Описание</code>\n\nНе добавляйте пароли или товары для выдачи. Проверьте правила раздела."
        row(
            InlineKeyboardButton(
                "Раздел FunPay ↗", url=f"https://funpay.com/lots/{section}/trade"
            )
        )
    else:
        found = db.rows("SELECT * FROM uploads WHERE id=?", int(arg))
        if not found:
            return page(ui, "uploads", "")
        r = found[0]
        if action == "upretry" and r["state"] == "blocked":
            with db.tx() as conn:
                conn.execute(
                    """UPDATE OR IGNORE uploads SET state='queued',due=0,checks=0,failures=0,note=''
                   WHERE id=? AND state='blocked'""",
                    (r["id"],),
                )
            return page(ui, "uprow", arg)
        if action == "upcancel":
            db.rows(
                "UPDATE uploads SET state='cancelled' WHERE id=? AND state IN ('queued','blocked')",
                r["id"],
            )
            return page(ui, "uploads", "")
        text = f"<b>№{r['id']}  ·  {pub.STATES[r['state']]}</b>\n{escape(r['title'])}\n{escape(r['description'][:300])}\n\nРаздел {r['section']}   ·   {r['price']} {r['currency']} × {r['qty']}\nПопыток отправки · {r['attempts']}\n{escape(r['note'])}"
        if r["due"] > now() and r["state"] in ("probe", "queued", "verify"):
            text += "\nПроверка после " + datetime.fromtimestamp(
                r["due"], UTC
            ).strftime("%d.%m %H:%M UTC")
        if r["lot"]:
            row(
                InlineKeyboardButton(
                    "Открыть лот ↗", url=f"https://funpay.com/lots/offer?id={r['lot']}"
                )
            )
        if r["state"] == "blocked":
            row(btn("Проверил, повторить", "upretry:" + arg))
        if r["state"] in ("queued", "blocked"):
            row(btn("Исключить из очереди", "upcancel:" + arg, "danger"))
    if action != "uploads":
        row(btn("‹ Публикации", "uploads"))
    row(btn("⌂ Главное меню", "home"))
    return text, kb
