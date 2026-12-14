import json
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


def terms(p):
    """Terms that would make an existing link unsafe to reuse if changed."""
    r = p["renewal"]
    return json.dumps(
        [
            p["section"],
            p["product_id"],
            p["currency"],
            r["template"],
            r["title"],
            r["hours"],
            r["price"],
        ],
        ensure_ascii=False,
    )


def prepare(c, db, fp):
    import publishing

    if db.get("commands") != "1" or db.get("inbox") != "1":
        return
    for sku, p in c["products"].items():
        r = p.get("renewal")
        if not r:
            continue
        signature = terms(p)
        key = "renewal-upload:" + signature
        if db.get(key):
            continue
        title = r["title"]
        prefix = f"Продление действующей аренды на {r['hours']} ч."
        desc = (
            prefix
            + " Новая аренда не выдаётся. Сначала напишите !продлить НОМЕР в исходном чате и дождитесь ссылки. Купите одну единицу. Вместо НОМЕР укажите исходный заказ FunPay."
            + commands(db, p, "НОМЕР")
        )
        with db.tx() as conn:
            if conn.execute("SELECT 1 FROM meta WHERE k=?", (key,)).fetchone():
                continue
            # Keep ownership and queue insertion atomic. Never adopt an unrelated CSV row.
            args = (
                p["section"],
                r["template"],
                title,
                publishing.normalize(title),
                str(r["price"]),
                r["stock"],
                desc,
                fp.currency.name,
            )
            existing = conn.execute(
                "SELECT * FROM uploads WHERE section=? AND normalized=? ORDER BY id DESC LIMIT 1",
                (args[0], args[3]),
            ).fetchone()
            if existing:
                legacy = conn.execute(
                    "SELECT 1 FROM meta WHERE k=?", ("renew:" + title,)
                ).fetchone()
                if (
                    not legacy
                    or existing["template"] != r["template"]
                    or existing["title"] != title
                    or existing["price"] != args[4]
                    or not existing["description"].startswith(prefix)
                ):
                    marker = "renew-conflict:" + signature
                    if conn.execute(
                        "INSERT OR IGNORE INTO meta VALUES(?, '1')", (marker,)
                    ).rowcount:
                        conn.execute(
                            "INSERT INTO notices(topic,body,action) VALUES('issues',?,'uploads')",
                            (
                                f"Конфликт лота продления · {sku}. Сверьте название и настройки раздела.",
                            ),
                        )
                    continue
                upload = existing["id"]
            else:
                upload = conn.execute(
                    """INSERT INTO uploads(section,template,title,normalized,price,qty,description,currency)
                    VALUES(?,?,?,?,?,?,?,?)""",
                    args,
                ).lastrowid
            conn.execute("INSERT INTO meta VALUES(?,?)", (key, str(upload)))


def listing(db, p, currency):
    upload = db.get("renewal-upload:" + terms(p))
    if not upload:
        raise ValueError("unpublished")
    rows = db.rows(
        "SELECT lot FROM uploads WHERE id=? AND state='done' AND currency=?",
        upload,
        currency,
    )
    if not rows or not str(rows[0][0]).isdecimal():
        raise ValueError("unpublished")
    return upload, rows[0][0]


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
        # Resolve the source locally before spending a FunPay request.
        row = db.rows(
            "SELECT sku FROM sales WHERE id=? AND buyer=? AND state='done' AND provider='kosell'",
            oid,
            buyer,
        )
        if not row:
            return "Активная аренда не найдена. Проверьте номер заказа."
        sku = row[0][0]
        p = c["products"][sku]
        try:
            upload, lot = listing(db, p, fp.currency.name)
        except (ValueError, KeyError):
            return "Лот продления пока недоступен. Повторите команду позже или напишите !оператор."
        key = f"extend:{buyer}:{sku}"
        old, _, until = db.get(key, "-:0").partition(":")
        if old != oid and int(until) > time.time():
            return "Уже запрошено другое продление. Напишите !оператор."
        _, _, r = check(c, db, fp, buyer, oid)
        with db.tx() as conn:
            prior = conn.execute(
                "SELECT v FROM meta WHERE k=?", ("bind:" + key,)
            ).fetchone()
            if (
                old == oid
                and int(until) > time.time()
                and prior
                and prior[0].startswith(upload + ":")
            ):
                cutoff = int(prior[0].partition(":")[2])
            else:
                cutoff = conn.execute(
                    "SELECT coalesce(max(rowid),0) FROM sales"
                ).fetchone()[0]
            conn.execute(
                "INSERT OR REPLACE INTO meta VALUES(?,?)",
                (key, f"{oid}:{int(time.time()) + 1800}"),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta VALUES(?,?)",
                ("bind:" + key, f"{upload}:{cutoff}"),
            )
        return f"Продление #{oid} на {r['hours']} ч. Купите одну единицу в течение 30 минут до окончания аренды.\nhttps://funpay.com/lots/offer?id={lot}"
    except Exception:
        return "Не удалось подтвердить аренду или цену. Не оплачивайте продление. Напишите !оператор."


def deliver(w, row, order, sku, p):
    db = w.db
    oid = row["id"]
    key = f"extend:{row['buyer']}:{sku}"
    request = db.get(key, "-:0")
    original, _, until = request.partition(":")
    r = p["renewal"]
    try:
        upload, _ = listing(db, p, w.fp.currency.name)
        binding = db.get("bind:" + key)
        linked, _, cutoff = binding.partition(":")
        if (
            linked != upload
            or not db.rows(
                "SELECT 1 FROM sales WHERE id=? AND rowid>?", oid, int(cutoff)
            )
            or order.amount != 1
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
    if db.reserve(oid, sku, 1, "extension", p, renewal=(key, request, binding)) is None:
        return
    uid = s["external"]
    receipt = kosell.call(
        w.c["panels"]["kosell"],
        f"rental/{uid}/extend-once",
        dict(hours=r["hours"], currency=p["currency"], max_price=r["max_price"]),
        "extend-" + oid,
    )
    if (
        receipt["success"] is not True
        or receipt["currency"] != p["currency"]
        or not 0 < supplier.money(receipt["price_paid"]) <= r["max_price"]
        or receipt["rental_uid"] != uid
        or receipt["hours_added"] != r["hours"]
    ):
        raise ValueError
    finance.provider_cost(db, oid, receipt["price_paid"], receipt["currency"])
    w.finish(oid, "done", "Аренда продлена", uid)
    try:
        sent = w.fp.send_message(
            order.chat_id,
            f"Аренда #{original} продлена на {r['hours']} ч."
            + commands(db, p, original),
            interlocutor_id=row["buyer"],
        )
        if not sent.id:
            raise ValueError("no confirmation")
    except Exception:
        db.alert(
            "issues", f"Продление #{oid} прошло. Сообщите покупателю.", "sale:" + oid
        )
