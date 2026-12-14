import sqlite3
import time
from contextlib import contextmanager
from urllib.parse import urljoin, urlsplit

import requests
from FunPayAPI import Account, exceptions

import catalog
import finance
import kosell
import notices
import pacing
import renewals
import supplier
from settings import positive, valid_url


def now():
    return int(time.time())


def check_location(response, **kwargs):
    if response.is_redirect:
        dest = urlsplit(urljoin(response.url, response.headers["location"]))
        if dest.scheme != "https" or dest.netloc != "funpay.com":
            raise ValueError("unexpected redirect")
        if response.request.method != "GET":
            raise ValueError("unexpected POST redirect")
    return response


def connect(c, db=None):
    fp = Account(
        c["golden_key"], c["user_agent"], locale="ru", max_retries=0, wait_on_429=False
    )
    fp.session.hooks["response"].append(check_location)
    if db is not None:
        pacing.install(fp, db, c.get("request_gap", 5))
    return fp.get()


class Store:
    def __init__(self, path):
        self.path = path
        with self.tx() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS stock(id INTEGER PRIMARY KEY, sku TEXT, code TEXT UNIQUE, sale TEXT);
            CREATE INDEX IF NOT EXISTS available ON stock(sku,sale);
            CREATE TABLE IF NOT EXISTS sales(id TEXT PRIMARY KEY, title TEXT, buyer INTEGER, state TEXT,
                sku TEXT, external TEXT, provider TEXT, created INTEGER, price REAL, currency TEXT, note TEXT DEFAULT '');
            CREATE TABLE IF NOT EXISTS order_reads(oid TEXT PRIMARY KEY, attempts INTEGER NOT NULL,due INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS sales_state ON sales(state);
            CREATE INDEX IF NOT EXISTS sales_created ON sales(created);
            CREATE TABLE IF NOT EXISTS notices(
                id INTEGER PRIMARY KEY,topic TEXT NOT NULL,body TEXT NOT NULL,action TEXT,
                attempts INTEGER DEFAULT 0,due INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS feedback(oid TEXT PRIMARY KEY, created INTEGER, baseline INTEGER,
                checked INTEGER DEFAULT 0, result TEXT DEFAULT '');
            CREATE TABLE IF NOT EXISTS uploads(
                id INTEGER PRIMARY KEY,section INTEGER NOT NULL,template INTEGER NOT NULL,title TEXT,normalized TEXT,
                price TEXT,qty INTEGER,description TEXT,currency TEXT,state TEXT DEFAULT 'queued',
                due INTEGER DEFAULT 0,attempts INTEGER DEFAULT 0,checks INTEGER DEFAULT 0,
                failures INTEGER DEFAULT 0,note TEXT DEFAULT '',lot TEXT);
            CREATE UNIQUE INDEX IF NOT EXISTS upload_unique ON uploads(section,normalized)
                WHERE state NOT IN ('cancelled','blocked');
            CREATE TABLE IF NOT EXISTS boosts(game INTEGER PRIMARY KEY, due INTEGER, note TEXT);
            """)
            db.executescript(notices.TRIGGERS)
            db.executescript(finance.SCHEMA)

    @contextmanager
    def tx(self, *, immediate=True):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if immediate:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def rows(self, sql, *params):
        # A standalone statement is atomic. Readers need no reserved writer lock.
        with self.tx(immediate=False) as db:
            return db.execute(sql, params).fetchall()

    def settings(self, *keys):
        marks = ",".join("?" for _ in keys)
        return dict(self.rows(f"SELECT k,v FROM meta WHERE k IN ({marks})", *keys))

    def get(self, k, default=""):
        r = self.rows("SELECT v FROM meta WHERE k=?", k)
        return r[0][0] if r else default

    def set(self, k, v):
        self.rows(
            """INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE
               SET v=excluded.v WHERE meta.v IS NOT excluded.v""",
            k,
            str(v),
        )

    def alert(self, topic, body, action="home"):
        if notices.enabled(self, topic):
            self.rows(
                "INSERT INTO notices(topic,body,action) VALUES (?,?,?)",
                topic,
                body,
                action,
            )

    def add(self, sku, lines):
        codes = [s.strip() for s in lines if s.strip()]
        if any(len(s) > 500 for s in codes):
            raise ValueError
        with self.tx() as db:
            return db.executemany(
                "INSERT OR IGNORE INTO stock(sku,code) VALUES(?,?)",
                [(sku, s) for s in codes],
            ).rowcount

    def count(self, sku):
        return self.rows(
            "SELECT count(*) FROM stock WHERE sku=? AND sale IS NULL", sku
        )[0][0]

    def ingest(self, sales, account):
        added = []
        with self.tx() as db:
            bound = db.execute("SELECT v FROM meta WHERE k='account'").fetchone()
            if bound and bound[0] != str(account):
                raise ValueError("wrong account")
            for s in sales:
                if s.status.name == "PAID":
                    result = db.execute(
                        """INSERT OR IGNORE INTO sales(id,title,buyer,state,created,price,currency)
                    VALUES(?,?,?,?,?,?,?)""",
                        (
                            s.id,
                            s.description,
                            s.buyer_id,
                            "new" if bound else "old",
                            now(),
                            s.price,
                            s.currency.name,
                        ),
                    )
                    if result.rowcount and bound:
                        added.append(s.id)
                else:
                    db.execute(
                        "UPDATE sales SET state='stop',note=? WHERE id=? AND state IN ('new','empty','review')",
                        (s.status.name, s.id),
                    )
            db.execute(
                "INSERT OR IGNORE INTO meta VALUES('account',?)", (str(account),)
            )

        return added

    def recover(self):
        return self.rows("""UPDATE sales SET state='unknown',note='Запуск после сбоя'
            WHERE state='sending' RETURNING id""")

    def reserve(self, oid, sku, qty, panel, rule=None, *, renewal=None):
        # Commit before the first irreversible request. Never recycle uncertain deliveries.
        with self.tx() as db:
            if not db.execute("SELECT 1 FROM meta WHERE k='run' AND v='1'").fetchone():
                return None
            if not db.execute(
                "UPDATE sales SET state='sending',sku=?,provider=?,note='' WHERE id=? AND state='new'",
                (sku, panel, oid),
            ).rowcount:
                return None
            if renewal:
                key, request, binding = renewal
                if (
                    int(request.partition(":")[2]) <= now()
                    or not db.execute(
                        "DELETE FROM meta WHERE k=? AND v=? AND EXISTS(SELECT 1 FROM meta WHERE k=? AND v=?)",
                        (key, request, "bind:" + key, binding),
                    ).rowcount
                ):
                    raise ValueError("expired or changed extension request")
                db.execute("DELETE FROM meta WHERE k=?", ("bind:" + key,))
            if panel:
                finance.seed(db, oid, qty, rule or {})
                return []
            rows = db.execute(
                "SELECT id,code FROM stock WHERE sku=? AND sale IS NULL ORDER BY id LIMIT ?",
                (sku, qty),
            ).fetchall()
            if len(rows) < qty:
                db.execute(
                    "UPDATE sales SET state='empty',note=? WHERE id=?",
                    (f"Нужно {qty} шт.", oid),
                )
                return None
            finance.seed(db, oid, qty, rule or {})
            db.executemany(
                "UPDATE stock SET sale=? WHERE id=?", [(oid, r["id"]) for r in rows]
            )
            return [r["code"] for r in rows]


def api(panel, action, **kw):
    r = requests.post(
        panel["url"],
        data=dict(key=panel["key"], action=action, **kw),
        timeout=15,
        allow_redirects=False,
    )
    if r.status_code != 200:
        raise ValueError("http")
    data = r.json()
    if not isinstance(data, dict) or "error" in data:
        raise ValueError("panel")
    return data


class Worker:
    def __init__(self, c, store, notify):
        self.c, self.db, self.notify = c, store, notify
        self.fp = None

    def finish(self, oid, state, note="", external=None):
        self.db.rows(
            "UPDATE sales SET state=?,note=?,external=coalesce(?,external) WHERE id=? AND state IN ('new','sending','panel')",
            state,
            note,
            external,
            oid,
        )
        self.notify(oid)

    def deliver(self, row):
        oid = row["id"]
        # Retry only a read. No supplier order or stock reservation has started.
        try:
            order = self.fp.get_order(oid)
        except (
            requests.Timeout,
            requests.ConnectionError,
            TimeoutError,
            exceptions.RateLimitedError,
            exceptions.RequestFailedError,
        ) as exc:
            status = getattr(exc, "status_code", None)
            if (
                status is not None
                and status not in (408, 429)
                and not 500 <= status <= 599
            ):
                raise
            with self.db.tx() as conn:
                if not conn.execute(
                    "SELECT 1 FROM sales WHERE id=? AND state='new'", (oid,)
                ).fetchone():
                    return
                last = conn.execute(
                    "SELECT attempts FROM order_reads WHERE oid=?", (oid,)
                ).fetchone()
                attempts = 1 + (last[0] if last else 0)
                if attempts >= 4:
                    conn.execute(
                        "UPDATE sales SET state='review',note='Карточка заказа недоступна после четырёх проверок. Выдача не начиналась.' WHERE id=?",
                        (oid,),
                    )
                    conn.execute("DELETE FROM order_reads WHERE oid=?", (oid,))
                else:
                    delay = max(self.c["interval"], 60) * 2 ** (attempts - 1)
                    conn.execute(
                        "INSERT OR REPLACE INTO order_reads VALUES(?,?,?)",
                        (oid, attempts, now() + delay),
                    )
                    conn.execute(
                        "UPDATE sales SET note=? WHERE id=?",
                        (
                            f"Нет ответа FunPay. Повтор проверки через {delay} с или позже. Попытка {attempts}/4.",
                            oid,
                        ),
                    )
            return
        if row["note"]:
            self.db.rows("DELETE FROM order_reads WHERE oid=?", oid)
        if order.status.name != "PAID" or order.order_secrets:
            return self.finish(oid, "stop", "Проверьте статус или выдачу FunPay")
        if (
            order.id != oid
            or order.seller_id != self.fp.id
            or order.buyer_id != row["buyer"]
            or order.chat_id
            != "users-" + "-".join(map(str, sorted((order.seller_id, order.buyer_id))))
        ):
            return self.finish(oid, "review", "Не совпадают данные заказа")
        qty = order.amount
        for sku, p in self.c["products"].items():
            if (
                p.get("renewal")
                and order.subcategory
                and order.subcategory.type.name == "COMMON"
                and order.subcategory.id == p["section"]
                and order.short_description == p["renewal"]["title"]
            ):
                return renewals.deliver(self, row, order, sku, p)
        match = [
            (k, p)
            for k, p in catalog.products(self.c, self.db).items()
            if order.subcategory
            and order.subcategory.type.name == "COMMON"
            and p["section"] == order.subcategory.id
            and p["title"].strip() == (order.short_description or "").strip()
        ]
        if len(match) != 1 or not positive(qty):
            return self.finish(oid, "review", "Проверьте правило и количество")
        sku, p = match[0]
        if p.get("source"):
            choices = [
                lot
                for lot in catalog.listings(self.db)
                if lot["section"] == p["section"] and lot["title"] == p["title"]
            ]
            if (
                len(choices) != 1
                or choices[0]["id"] != p["source"]
                or choices[0]["auto"]
                or now() - int(self.db.get("catalog", 0)) > 7200
            ):
                return self.finish(
                    oid, "review", "Нужна актуальная уникальная привязка"
                )
        panel = p.get("panel")
        if panel == "kosell":
            if qty * p["hours"] > p["limit"]:
                return self.finish(oid, "review", "Превышен лимит часов")
        elif panel and panel != "reloadly":
            target = (
                order.player
                if p["field"] == "player"
                else order.get_field_value_any(p["field"])
            )
            if not valid_url(target, p["hosts"]) or qty * p["units"] > p["limit"]:
                return self.finish(oid, "review", "Проверьте ссылку и лимит")
        elif qty > 5:
            return self.finish(oid, "review", "Более 5 единиц")
        if panel:
            try:
                card_api = supplier.preflight(self.db, self.c["panels"], p, qty, api)
            except supplier.LowBalance:
                return self.finish(
                    oid,
                    "review",
                    f"{panel} · недостаточно средств с учётом лимита или превышена цена. Закупки не было.",
                )
            except Exception:
                return self.finish(
                    oid,
                    "review",
                    f"{panel} · проверьте режим, количество, валюту, цену и баланс. Закупки не было.",
                )
        codes = self.db.reserve(oid, sku, qty, panel, p)
        if codes is None:
            self.notify(oid)
            return
        try:
            if panel == "kosell":
                data = kosell.rent(self.c["panels"][panel], p, qty, oid)
                external = data["rental_uid"]
                if row["currency"] == "RUB":
                    finance.provider_cost(self.db, oid, data.get("price_rub"), "RUB")
                else:
                    finance.provider_cost(self.db, oid, data.get("price_paid"), "USD")
                state = "panel"
            elif panel == "reloadly":
                external, body = supplier.purchase(
                    card_api, self.c["panels"][panel], p, oid, self.db
                )
                latest = self.fp.get_order(oid)
                if (
                    latest.id != oid
                    or latest.status.name != "PAID"
                    or latest.order_secrets
                    or latest.seller_id != self.fp.id
                    or latest.buyer_id != row["buyer"]
                    or latest.chat_id != order.chat_id
                    or self.db.get("run") != "1"
                ):
                    raise ValueError("order changed")
                sent = self.fp.send_message(
                    order.chat_id,
                    f"Спасибо за заказ #{oid}! Ваша карта\n" + body,
                    interlocutor_id=row["buyer"],
                )
                if not sent.id or body not in (sent.text or ""):
                    raise ValueError("delivery")
                state = "done"
            elif panel:
                result = api(
                    self.c["panels"][panel],
                    "add",
                    service=p["service"],
                    link=target,
                    quantity=qty * p["units"],
                )
                external = str(result["order"])
                if not external.isdecimal() or int(external) <= 0:
                    raise ValueError
                state = "panel"
            else:
                sent = self.fp.send_message(
                    order.chat_id,
                    f"Заказ #{oid} • Спасибо за покупку!\n" + "\n".join(codes),
                    interlocutor_id=order.buyer_id,
                )
                if not sent.id or not all(code in (sent.text or "") for code in codes):
                    raise ValueError
                state, external = "done", None
        except Exception:
            return self.finish(oid, "unknown", "Проверьте историю вручную")
        self.finish(oid, state, external=external)
        if not panel:
            left = self.db.count(sku)
            if left <= p.get("low", 3) and (left == 0 or left + qty > p.get("low", 3)):
                self.db.alert(
                    "stock", f"📦 Остаток {sku} · {left} шт. Пополните склад.", "stock"
                )

    def rental(self, r):
        oid = r["id"]
        try:
            credentials = kosell.delivery(self.c["panels"]["kosell"], r["external"])
            if credentials is None:
                return
            order = self.fp.get_order(oid)
            chat = "users-" + "-".join(map(str, sorted((self.fp.id, r["buyer"]))))
            if (
                order.id != oid
                or order.status.name != "PAID"
                or order.order_secrets
                or order.seller_id != self.fp.id
                or order.buyer_id != r["buyer"]
                or order.chat_id != chat
            ):
                raise ValueError("order changed")
            with self.db.tx() as db:
                if not db.execute(
                    "UPDATE sales SET state='sending' WHERE id=? AND state='panel' AND EXISTS (SELECT 1 FROM meta WHERE k='run' AND v='1')",
                    (oid,),
                ).rowcount:
                    return
            tip = renewals.commands(self.db, self.c["products"][r["sku"]], oid)
            sent = self.fp.send_message(
                chat,
                f"Здравствуйте! Ваша аренда по заказу #{oid} готова.\nЛогин: {credentials[0]}\nПароль: {credentials[1]}{tip}",
                interlocutor_id=r["buyer"],
            )
            if not sent.id or not all(x in (sent.text or "") for x in credentials):
                raise ValueError("delivery")
        except Exception:
            return self.finish(oid, "unknown", "Проверьте аренду и чат")
        self.finish(oid, "done", "Аренда выдана")

    def track(self, r):
        if r["provider"] == "kosell":
            return self.rental(r)
        result = api(self.c["panels"][r["provider"]], "status", order=r["external"])
        finance.provider_cost(
            self.db, r["id"], result.get("charge"), result.get("currency")
        )
        status = result["status"].lower()
        if status in ("pending", "processing", "in progress", "inprogress", "queued"):
            if r["note"]:
                self.db.rows("UPDATE sales SET note='' WHERE id=?", r["id"])
        elif status == "completed":
            self.finish(r["id"], "done", "Панель завершила заказ")
        elif status in (
            "partial",
            "canceled",
            "cancelled",
            "refunded",
            "failed",
            "error",
        ):
            self.finish(r["id"], "unknown", status)
        else:
            self.finish(r["id"], "unknown", "Неизвестный ответ панели")

    def boost(self, game):
        try:
            delay = self.fp.raise_lots(game)
            note = "Поднято"
        except Exception as exc:
            delay = getattr(exc, "wait_time", None)
            note = "Ожидание" if delay else "Ошибка"
        self.db.rows(
            "INSERT OR REPLACE INTO boosts VALUES(?,?,?)",
            game,
            now() + max(60, int(delay or 7200)) + 5,
            note,
        )

    def visibility(self, sku, p):
        lot = p["lot"]
        key = f"hidden:{lot}"
        restore = self.db.get(key) == sku
        available = self.db.count(sku)
        if bool(available) != restore or int(self.db.get(f"check:{lot}", 0)) > now():
            return
        self.db.set(f"check:{lot}", now() + 3600)
        fields = self.fp.get_lot_fields(lot)
        if (
            fields.lot_id != lot
            or fields.auto_delivery
            or fields.secrets
            or not fields.subcategory
            or fields.subcategory.id != p["section"]
            or fields.title_ru.strip() != p["title"].strip()
        ):
            raise ValueError("mismatch")
        if self.db.get("run") != "1" or self.db.count(sku) != available:
            return
        if fields.active != restore:
            fields.active = restore
            if restore and fields.amount is not None:
                fields.amount = available
            self.fp.save_lot(fields)
            self.db.alert(
                "uploads" if restore else "stock",
                f"📦 Лот {lot} · "
                + ("восстановлен" if restore else "скрыт до пополнения"),
                "stock",
            )
            self.db.set(key, "" if restore else sku)
            self.db.set("refresh_catalog", 1)
            self.db.set(f"check:{lot}", 0)
        elif restore:
            self.db.set(key, "")
        self.db.set(f"issue:{lot}", "")

    def sync(self):
        sales = []
        cursor = None
        for _ in range(20):
            cursor, page, *_ = self.fp.get_sales(start_from=cursor, state="paid")
            sales.extend(page)
            if not cursor or not page:
                break
        else:
            raise RuntimeError("pagination")
        added = self.db.ingest(sales, self.fp.id)
        self.db.set("sync", now())
        for oid in added:
            self.notify(oid)
        if self.db.get("run") != "1":
            return
        for r in self.db.rows(
            """SELECT * FROM sales WHERE state='new' AND NOT EXISTS
              (SELECT 1 FROM order_reads WHERE oid=sales.id AND due>?) ORDER BY rowid LIMIT 20""",
            now(),
        ):
            if self.db.get("run") != "1" or int(self.db.get("fp_after", 0)) > now():
                break
            try:
                self.deliver(r)
            except Exception:
                self.db.rows(
                    """UPDATE sales SET state=CASE WHEN state='sending' THEN 'unknown' ELSE 'review' END,
                    note='Ошибка обработки заказа' WHERE id=? AND state IN ('sending','new')""",
                    r["id"],
                )
                self.notify(r["id"])
        for r in self.db.rows("SELECT * FROM sales WHERE state='panel'"):
            if self.db.get("run") != "1" or int(self.db.get("fp_after", 0)) > now():
                break
            try:
                self.track(r)
            except Exception:
                self.db.rows(
                    "UPDATE sales SET note='Статус недоступен' WHERE id=?", r["id"]
                )
                if r["note"] != "Статус недоступен":
                    self.db.alert(
                        "issues",
                        f"⚠️ Нет ответа от панели · #{r['id']}",
                        "sale:" + r["id"],
                    )
        if int(self.db.get("fp_after", 0)) > now():
            return
        for sku, p in catalog.products(self.c, self.db).items():
            if "lot" in p and self.db.get("run") == "1":
                try:
                    self.visibility(sku, p)
                except Exception:
                    self.db.set(f"issue:{p['lot']}", "Ошибка синхронизации лота")
        for game in catalog.categories(self.c, self.db):
            if self.db.get("run") == "1" and not self.db.rows(
                "SELECT 1 FROM boosts WHERE game=? AND due>?", game, now()
            ):
                self.boost(game)
