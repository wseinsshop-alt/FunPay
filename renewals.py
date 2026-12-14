import re
import time

import finance
import kosell
import supplier


def commands(db, p, oid):
    if db.get("inbox") != "1":
        return ""
    lines = []
    if db.get("commands") == "1":
        if p.get("renewal"):
            lines.append(f"!продлить {oid} — получить ссылку на продление")
        lines.extend(
            [
                f"!статус {oid} — состояние заказа",
                "!оператор — позвать продавца",
                "!помощь — список команд",
            ]
        )
    if db.get("guard") == "1":
        lines.append(f"!код {oid} — Steam Guard")
    return "\n\nКоманды в чате\n" + "\n".join(lines) if lines else ""


def prepare(c, db, fp):
    import publishing

    for p in c["products"].values():
        r = p.get("renewal")
        if not r or db.get("commands") != "1" or db.get("inbox") != "1":
            continue
        if db.get("renew:" + r["title"]):
            continue
        desc = (
            f"Продление действующей аренды на {r['hours']} ч. Новая аренда не выдаётся. Сначала напишите !продлить НОМЕР в исходном чате и дождитесь ссылки. Купите одну единицу. Вместо НОМЕР укажите исходный заказ FunPay."
            + commands(db, p, "НОМЕР")
        )
        if publishing.enqueue(
            db,
            p["section"],
            r["template"],
            [(r["title"], str(r["price"]), r["stock"], desc)],
            fp.currency.name,
        ):
            db.set("renew:" + r["title"], "1")


def check(c, db, fp, buyer, oid):
    rows = db.rows(
        "SELECT * FROM sales WHERE id=? AND buyer=? AND state='done' AND provider='kosell'",
        oid,
        buyer,
    )
    if not rows:
        raise ValueError
    s = rows[0]
    p = c["products"][s["sku"]]
    r = p["renewal"]
    uid = s["external"]
    if not re.fullmatch("[a-zA-Z0-9_-]{1,128}", uid):
        raise ValueError
    order = fp.get_order(oid)
    chat = "users-" + "-".join(map(str, sorted((buyer, fp.id))))
    if (
        order.id != oid
        or order.seller_id != fp.id
        or order.buyer_id != buyer
        or order.chat_id != chat
        or order.status.name not in ("PAID", "CLOSED")
    ):
        raise ValueError
    panel = c["panels"]["kosell"]
    active = kosell.call(panel, "rental/active")
    if not any(
        x["rental_uid"] == uid
        and x["product_id"] == p["product_id"]
        and x["status"].lower() == "active"
        and x["time_remaining_seconds"] > 0
        for x in active
    ):
        raise ValueError
    q = kosell.call(
        panel, "rental/calculate-extend-price", dict(rental_uid=uid, hours=r["hours"])
    )
    if (
        q["product_id"] != p["product_id"]
        or q["hours"] != r["hours"]
        or not 0 < supplier.money(q["total_" + p["currency"].lower()]) <= r["max_price"]
    ):
        raise ValueError
    supplier.preflight(db, c["panels"], dict(p, max_price=r["max_price"]), 1, None)
    return s, p, r


def link(c, db, fp, buyer, oid):
    try:
        s, p, r = check(c, db, fp, buyer, oid)
        lot = db.rows(
            "SELECT lot FROM uploads WHERE section=? AND title=? AND price=? AND state='done'",
            p["section"],
            r["title"],
            str(r["price"]),
        )
        if not lot or not db.get("renew:" + r["title"]):
            return "Лот продления пока недоступен. Повторите команду позже или напишите !оператор."
        key = f"extend:{buyer}:{s['sku']}"
        old, _, until = db.get(key, "-:0").partition(":")
        if old != oid and int(until) > time.time():
            return "Уже запрошено другое продление. Напишите !оператор."
        db.set(key, f"{oid}:{int(time.time()) + 1800}")
        return f"Продление #{oid} на {r['hours']} ч. Купите одну единицу в течение 30 минут до окончания аренды.\nhttps://funpay.com/lots/offer?id={lot[0][0]}"
    except Exception:
        return "Не удалось подтвердить аренду или цену. Не оплачивайте продление. Напишите !оператор."


def deliver(w, row, order, sku, p):
    db = w.db
    oid = row["id"]
    key = f"extend:{row['buyer']}:{sku}"
    original, _, until = db.get(key, "-:0").partition(":")
    r = p["renewal"]
    try:
        if (
            order.amount != 1
            or int(until) < time.time()
            or row["price"] < r["price"]
            or row["currency"] != w.fp.currency.name
        ):
            raise ValueError
        s, _, _ = check(w.c, db, w.fp, row["buyer"], original)
        if s["sku"] != sku:
            raise ValueError
    except Exception:
        return w.finish(
            oid, "review", "Сверьте исходную аренду, цену и запрос продления"
        )
    if db.reserve(oid, sku, 1, "extension", p) is None:
        return
    db.set(key, "-:0")
    uid = s["external"]
    receipt = kosell.call(
        w.c["panels"]["kosell"],
        f"rental/{uid}/extend-once",
        dict(hours=r["hours"], currency=p["currency"], max_price=r["max_price"]),
        "extend-" + oid,
    )
    if (
        not receipt["success"]
        or receipt["rental_uid"] != uid
        or receipt["hours_added"] != r["hours"]
    ):
        raise ValueError
    finance.provider_cost(db, oid, receipt["price_paid"], receipt["currency"])
    w.finish(oid, "done", "Аренда продлена", uid)
    try:
        w.fp.send_message(
            order.chat_id,
            f"Аренда #{original} продлена на {r['hours']} ч."
            + commands(db, p, original),
            interlocutor_id=row["buyer"],
        )
    except Exception:
        db.alert(
            "issues", f"Продление #{oid} прошло. Сообщите покупателю.", "sale:" + oid
        )
