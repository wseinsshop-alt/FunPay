"""Resumable, single-writer FunPay listing queue."""

import csv
import io
import json
import re
from decimal import Decimal
from html import escape

from bs4 import BeautifulSoup
from FunPayAPI import enums, exceptions, types, utils

from shop import now

STATES = {
    "queued": "В очереди",
    "probe": "Сверка",
    "verify": "Подтверждение",
    "done": "Опубликован",
    "exists": "Уже есть",
    "blocked": "Проверить",
    "cancelled": "Отменён",
}


def normalize(title):
    return " ".join(title.split()).casefold()


def parse(text):
    if len(text) > 400000:
        raise ValueError("Файл больше 400 000 символов.")
    result = []
    titles = set()
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")), delimiter=";", strict=True)
    try:
        for fields in reader:
            if not fields or not any(v.strip() for v in fields):
                continue
            if len(fields) != 4:
                raise ValueError(f"Строка {reader.line_num} · нужны четыре столбца.")
            title, price, amount, desc = (v.strip() for v in fields)
            price = price.replace(",", ".")
            if (
                not title
                or len(title) > 100
                or "\n" in title
                or "\r" in title
                or not desc
                or len(desc) > 3000
                or not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,2})?", price)
                or Decimal(price) <= 0
                or not re.fullmatch("[1-9][0-9]{0,5}", amount)
            ):
                raise ValueError(
                    f"Строка {reader.line_num} · проверьте название, цену, количество и описание."
                )
            if normalize(title) in titles:
                raise ValueError(f"Повтор названия в строке {reader.line_num}.")
            titles.add(normalize(title))
            result.append((title, price, int(amount), desc))
    except csv.Error:
        raise ValueError(f"Проверьте кавычки в строке {reader.line_num}.") from None
    if not 1 <= len(result) <= 500:
        raise ValueError("Одна партия содержит от 1 до 500 лотов.")
    return result


def enqueue(db, section, template, items, currency):
    with db.tx() as conn:
        added = 0
        for title, price, qty, desc in items:
            added += conn.execute(
                """INSERT OR IGNORE INTO uploads
                (section,template,title,normalized,price,qty,description,currency)
                VALUES(?,?,?,?,?,?,?,?)""",
                (
                    section,
                    template,
                    title,
                    normalize(title),
                    price,
                    qty,
                    desc,
                    currency,
                ),
            ).rowcount
    return added


def blank(fp, section):
    # The normal editor assumes a numeric price and populated payment table.
    # A new offer often has neither.
    response = fp.method(
        "get", f"lots/offerEdit?node={section}", {}, {}, raise_not_200=True
    )
    form = BeautifulSoup(response.content.decode(), "lxml").select_one(
        "form.form-offer-editor"
    )
    if form is None:
        raise Invalid(
            "Нет формы создания. Проверьте раздел, доступ и уведомления FunPay"
        )
    fields = {}
    for control in form.select("input[name],select[name]"):
        if control.has_attr("disabled"):
            continue
        name = control["name"]
        if control.name == "select":
            option = control.select_one("option[selected]")
            if option:
                fields[name] = option.get("value", "")
        elif control.get("type") not in ("checkbox", "radio") or control.has_attr(
            "checked"
        ):
            fields[name] = control.get("value", "")
    if fields.get("offer_id") not in ("0", "", None) or fields.get("node_id") != str(
        section
    ):
        raise Invalid("Неверная форма раздела")
    if fields.get("csrf_token"):
        fp.csrf_token = fields["csrf_token"]
    unit = form.select_one(".form-control-feedback")
    currency = utils.parse_currency(unit.get_text(strip=True)) if unit else fp.currency
    sub = fp.get_subcategory(enums.SubCategoryTypes.COMMON, section)
    fields["price"] = "0"
    fields["amount"] = "0"
    return types.LotFields(0, fields, sub, currency)


def editor(fp, r, existing):
    template = r["template"]
    if template and not any(str(lot.id) == str(template) for lot in existing):
        raise Invalid("В разделе нет указанного шаблона")
    form = fp.get_lot_fields(template) if template else blank(fp, r["section"])
    if (
        not form.subcategory
        or form.subcategory.id != r["section"]
        or form.subcategory.type != enums.SubCategoryTypes.COMMON
        or form.currency.name != r["currency"]
        or int(form.fields.get("node_id", 0)) != r["section"]
    ):
        raise Invalid("Проверьте валюту и раздел")
    # Keep category-specific choices, never copy fulfillment secrets or private messages.
    fields = {
        k: v
        for k, v in form.fields.items()
        if k.startswith("fields[")
        and not any(
            x in k.lower()
            for x in (
                "secret",
                "delivery",
                "payment_msg",
                "images",
                "summary",
                "desc",
                "password",
                "login",
            )
        )
    }
    for key in ("offer_type_id", "server_id", "side_id", "location", "query"):
        if key in form.fields:
            fields[key] = form.fields[key]
    fields.update(
        offer_id="0",
        node_id=str(r["section"]),
        form_created_at=str(now()),
        active="on",
        price=r["price"],
        amount=str(r["qty"]),
        secrets="",
        auto_delivery="",
        deleted="",
    )
    for lang in ("ru", "en"):
        fields[f"fields[summary][{lang}]"] = r["title"]
        fields[f"fields[desc][{lang}]"] = r["description"]
    return types.LotFields(0, fields, form.subcategory, form.currency)


class Invalid(Exception):
    pass


def running(db):
    return db.get("run") == "1" and db.get("publish") == "1"


def update(db, r, state, note="", delay=0, lot=None):
    return db.rows(
        """UPDATE uploads SET state=?,note=?,due=?,lot=?
        WHERE id=? AND state NOT IN ('cancelled','done','exists') RETURNING id""",
        state,
        note,
        now() + delay,
        lot,
        r["id"],
    )


def blocked(db, r, report, note):
    if update(db, r, "blocked", note):
        report(f"⚠️ Лот №{r['id']} · {escape(r['title'])}\n{escape(note)}")


def retry(db, r, exc, report):
    status = getattr(exc, "status_code", 0)
    if status in (401, 403) or isinstance(exc, exceptions.UnauthorizedError):
        db.set("publish", 0)
        report("Публикации на паузе. Проверьте авторизацию и ограничения FunPay.")
        return
    if isinstance(exc, exceptions.LotSavingError) and getattr(exc, "errors", None):
        return blocked(
            db,
            r,
            report,
            "Проверьте поля лота · " + ", ".join(map(str, exc.errors))[:150],
        )
    if (
        (
            isinstance(exc, ValueError)
            and r["state"] != "verify"
            and not isinstance(exc, json.JSONDecodeError)
        )
        or status in (400, 404, 422)
        or isinstance(
            exc, (exceptions.LotParsingError, KeyError, AttributeError, TypeError)
        )
    ):
        return blocked(db, r, report, "Проверьте раздел и обязательные поля шаблона")
    failures = r["failures"] + 1
    delay = min(3600, 30 * 2 ** min(7, failures))
    if status == 429 or isinstance(exc, exceptions.RateLimitedError):
        raw = getattr(getattr(exc, "response", None), "headers", {}).get(
            "Retry-After", ""
        )
        delay = max(
            delay,
            int(raw) if raw.isdecimal() else 300,
            int(getattr(exc, "wait", 0)) + 1,
        )
        db.set("publish_after", now() + delay)
    if isinstance(exc, exceptions.LotSavingError):
        db.set("publish", 0)
        report(
            "FunPay отклонил публикацию. Проверьте уведомления площадки перед продолжением."
        )
        return blocked(db, r, report, "Отказ FunPay")
    db.rows(
        "UPDATE uploads SET due=?,failures=?,note=? WHERE id=?",
        now() + delay,
        failures,
        f"Повтор после {type(exc).__name__}",
        r["id"],
    )


def step(db, fp, report):
    if not running(db) or int(db.get("publish_after", 0)) > now():
        return
    rows = db.rows(
        """SELECT * FROM uploads WHERE state IN ('queued','probe','verify') AND due<=?
        ORDER BY CASE state WHEN 'queued' THEN 1 ELSE 0 END,due,id LIMIT 1""",
        now(),
    )
    if not rows:
        return
    r = rows[0]
    try:
        existing = fp.get_my_subcategory_lots(r["section"], locale="ru")
        if any(not lot.title for lot in existing):
            return blocked(db, r, report, "Невозможно сверить названия в этом разделе")
        matches = [
            lot for lot in existing if normalize(lot.title or "") == r["normalized"]
        ]
        if len(matches) > 1:
            return blocked(db, r, report, "Несколько объявлений с таким названием")
        if matches:
            state = "done" if r["attempts"] else "exists"
            update(db, r, state, lot=str(matches[0].id))
            db.set("refresh_catalog", 1)
            if not db.rows(
                "SELECT 1 FROM uploads WHERE state IN ('queued','probe','verify') LIMIT 1"
            ):
                total = db.rows("SELECT count(*) FROM uploads WHERE state='blocked'")[
                    0
                ][0]
                report(f"✓ Очередь пройдена. Требуют проверки · {total}")
            return
        if r["state"] == "verify":
            if r["checks"] >= 3:
                return blocked(
                    db,
                    r,
                    report,
                    "FunPay принял запрос, но объявление не найдено. Сверьте вручную",
                )
            db.rows(
                "UPDATE uploads SET checks=checks+1,due=? WHERE id=?",
                now() + 120,
                r["id"],
            )
            return
        if r["state"] == "probe" and r["checks"] < 1:
            db.rows(
                "UPDATE uploads SET checks=checks+1,due=? WHERE id=?",
                now() + 90,
                r["id"],
            )
            return
        form = editor(fp, r, existing)
        if not running(db) or not db.rows(
            """UPDATE uploads SET state='probe',attempts=attempts+1,checks=0,due=?,note='Сверка после отправки'
                WHERE id=? AND state IN ('queued','probe') RETURNING id""",
            now() + 90,
            r["id"],
        ):
            return
        fp.save_lot(form)
        update(db, r, "verify", "Проверяем публикацию", 15)
    except Invalid as exc:
        blocked(db, r, report, str(exc))
    except Exception as exc:
        retry(db, r, exc, report)
