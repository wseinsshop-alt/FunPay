from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as Obj
from unittest.mock import Mock

import pytest
import telebot
from FunPayAPI import Account, enums

from dashboard import Dashboard, allowed
from settings import valid_url
from shop import Store, Worker


@pytest.fixture
def w(tmp_path):
    db = Store(tmp_path / "db")
    c = dict(
        owner=77,
        interval=60,
        categories=[1],
        products={"test": dict(title="Pass", section=4)},
        panels={},
    )
    w = Worker(c, db, Mock())
    fp = w.fp = Mock(id=42)
    fp.raise_lots.return_value = 900
    fp.get_sales.return_value = (
        None,
        [
            Obj(
                id="ABC",
                description="<Pass>",
                status=enums.OrderStatuses.PAID,
                buyer_id=10,
                price=99,
                currency=enums.Currency.RUB,
            )
        ],
    )
    fp.get_order.return_value = Obj(
        id="ABC",
        status=enums.OrderStatuses.PAID,
        buyer_id=10,
        seller_id=42,
        chat_id="users-10-42",
        amount=1,
        order_secrets=[],
        subcategory=Obj(id=4, type=enums.SubCategoryTypes.COMMON),
        short_description="Pass",
    )
    fp.send_message.side_effect = lambda chat, text, **kw: Obj(id=32, text=text)
    db.ingest([], 42)
    db.set("run", 1)
    db.add("test", ["key1", "key1", "key2"])
    return w


def state(w):
    return w.db.rows("SELECT state FROM sales")[0][0]


def test_baseline(w):
    w.db.rows('DELETE FROM meta WHERE k="account"')
    w.sync()
    w.sync()
    assert state(w) == "old"
    w.fp.send_message.assert_not_called()
    with pytest.raises(ValueError):
        w.db.ingest([], 3)


def test_once(w):
    w.fp.get_order.return_value.amount = 2
    w.sync()
    w.sync()
    assert state(w) == "done"
    assert w.db.count("test") == 0
    w.fp.send_message.assert_called_once()
    assert "key1\nkey2" in w.fp.send_message.call_args.args[1]
    w.fp.raise_lots.assert_called_once_with(1)
    assert w.db.add("test", ["key1"]) == 0


@pytest.mark.parametrize(
    "field,value",
    [
        ("seller_id", 5),
        ("buyer_id", 22),
        ("chat_id", "users-1-2"),
        ("amount", None),
        ("amount", 0),
        ("amount", 1.2),
        ("short_description", "Pass 2"),
        ("status", enums.OrderStatuses.REFUNDED),
        ("order_secrets", ["issued"]),
    ],
)
def test_reject(w, field, value):
    setattr(w.fp.get_order.return_value, field, value)
    w.sync()
    assert state(w) in ("review", "stop")
    assert w.db.count("test") == 2
    w.fp.send_message.assert_not_called()


def test_pause_shortage(w):
    w.db.set("run", 0)
    w.sync()
    assert state(w) == "new"
    w.fp.raise_lots.assert_not_called()
    w.db.set("run", 1)
    w.fp.get_order.return_value.amount = 3
    w.sync()
    assert state(w) == "empty"
    assert w.db.count("test") == 2


@pytest.mark.parametrize("error", [TimeoutError, lambda *a, **kw: Obj(id=0)])
def test_ambiguous(w, error):
    w.fp.send_message.side_effect = error
    w.sync()
    w.sync()
    assert state(w) == "unknown"
    assert w.db.count("test") == 1
    w.fp.send_message.assert_called_once()


def test_parallel(w):
    w.db.ingest(w.fp.get_sales.return_value[1], 42)
    with ThreadPoolExecutor(4) as pool:
        results = list(
            pool.map(lambda _: w.db.reserve("ABC", "test", 1, None), range(8))
        )
    assert results.count(["key1"]) == 1


def test_supplier(w, monkeypatch):
    w.c["panels"]["a"] = dict(url="https://panel.example/api/v2", key="test")
    w.c["products"]["test"].update(
        panel="a",
        service=2,
        units=10,
        limit=20,
        field="player",
        hosts=["target.example"],
    )
    w.fp.get_order.return_value.player = "https://target.example/page"
    post = Mock()
    post.return_value.status_code = 200
    post.return_value.json.side_effect = [
        {"order": 123},
        {"status": "Pending"},
        {"status": "Completed"},
    ]
    monkeypatch.setattr("requests.post", post)
    w.sync()
    assert state(w) == "panel"
    w.sync()
    assert state(w) == "done"
    assert [c.kwargs["data"]["action"] for c in post.call_args_list] == [
        "add",
        "status",
        "status",
    ]
    assert post.call_args_list[0].kwargs["data"]["quantity"] == 10
    assert w.db.count("test") == 2


@pytest.mark.parametrize(
    "url",
    [
        "http://a",
        "https://a.fake",
        "https://a@b",
        "https://b@a",
        "https://a:444",
        "https://a x",
        None,
    ],
)
def test_urls(url):
    assert not valid_url(url, ["a"])


def test_ui(w):
    assert not allowed(77, Obj(type="group", id=77), Obj(id=77))
    assert not allowed(77, Obj(type="private", id=77), Obj(id=88))
    w.sync()
    ui = Dashboard(w.c, w.db, telebot.TeleBot("1234:" + "A" * 35, threaded=False))
    for page in (
        "home",
        "stock",
        "lots",
        "orders",
        "stats",
        "attention",
        "sale:ABC",
        "panels",
        "confirm",
        "boost",
        "off",
        "confirm",
    ):
        text, kb = ui.page(page)
        assert kb.to_json() and "key1" not in text and "<Pass>" not in text
    button = kb.keyboard[-2][0].callback_data
    assert button.startswith("on:")
    ui.page(button)
    assert w.db.get("run") == "1"
    ui.page("off")
    assert "устарело" in ui.page(button)[0]
    assert w.db.get("run") == "0"


def test_client_contract():
    fp = Account("test", locale="ru", max_retries=0, wait_on_429=False)
    fp.get_subcategory = Mock(return_value=None)
    raw = dict(
        order_uid="A",
        section=dict(local_id=4, type_id="lot"),
        buyer=dict(user_id=10),
        seller=dict(user_id=42),
        currency="RUB",
        amount="200",
        status="paid",
        chat=dict(node_name="users-10-42"),
        type_data=dict(
            amount="2",
            fields=dict(
                summary=dict(name="Title", field_type_id=1, value={"ru": "Pass"})
            ),
        ),
    )
    order = fp._Account__parse_order(raw, "ru")
    assert (
        order.amount == 2
        and order.short_description == "Pass"
        and order.status.name == "PAID"
    )


def test_kosell(w, monkeypatch):
    w.c["panels"]["kosell"] = {"key": "fake"}
    w.c["products"]["test"].update(
        panel="kosell", product_id=7, hours=2, limit=4, currency="RUB", max_price=100
    )
    req = Mock()
    req.return_value.status_code = 200
    req.return_value.json.side_effect = [
        dict(rental_uid="test", product_id=7, duration_hours=2),
        dict(rental_uid="test", state="checking", refunded=False),
        dict(rental_uid="test", state="ready", refunded=False),
        dict(steam_login="demo", steam_password="temp-fake"),
    ]
    monkeypatch.setattr("requests.request", req)
    w.sync()
    assert state(w) == "panel"
    w.fp.send_message.assert_not_called()
    w.sync()
    w.sync()
    assert state(w) == "done"
    assert req.call_args_list[0].kwargs["headers"]["Idempotency-Key"] == "funpay-ABC"
    assert req.call_args_list[0].kwargs["json"]["max_price"] == 100
    assert req.call_count == 4
    w.fp.send_message.assert_called_once()
    assert "temp-fake" not in str(dict(w.db.rows("SELECT * FROM sales")[0]))


def test_visibility(w):
    p = w.c["products"]["test"]
    p["lot"] = 989
    fields = w.fp.get_lot_fields.return_value = Obj(
        lot_id=989,
        subcategory=Obj(id=4),
        active=True,
        title_ru="Pass",
        amount=1,
        auto_delivery=False,
        secrets=[],
    )
    w.fp.get_order.return_value.amount = 2
    w.sync()
    assert not fields.active
    w.db.add("test", ["key3"])
    w.sync()
    assert fields.active and fields.amount == 1
    assert w.fp.save_lot.call_count == 2


@pytest.mark.parametrize("active,auto", [(False, False), (True, True)])
def test_leave_manual_lot(w, active, auto):
    w.c["products"]["test"]["lot"] = 989
    w.fp.get_lot_fields.return_value = Obj(
        lot_id=989,
        subcategory=Obj(id=4),
        active=active,
        title_ru="Pass",
        amount=1,
        auto_delivery=auto,
        secrets=[],
    )
    w.fp.get_order.return_value.amount = 2
    w.sync()
    w.db.add("test", ["key3"])
    w.sync()
    w.fp.save_lot.assert_not_called()


def test_wizard(monkeypatch, tmp_path):
    import configure
    from settings import read

    path = tmp_path / "config.toml"
    monkeypatch.setattr("builtins.input", Mock(side_effect=["77", 'Browser "UA"']))
    monkeypatch.setattr(
        "configure.getpass", Mock(side_effect=["1234:" + "A" * 35, "test"])
    )
    configure.setup(path)
    configure.setup(path)
    c = read(path)
    assert c["owner"] == 77 and c["user_agent"] == 'Browser "UA"'
    import re

    example = re.sub(r"^# (?=\[|\w+ = )", "", path.read_text(), flags=re.M).replace(
        'key = ""', 'key = "fake"'
    )
    path.write_text(example)
    assert len(read(path)["products"]) == 3


def test_telegram_binding(w):
    import catalog
    from shop import now

    lot = Obj(
        title="Pass",
        id=842,
        subcategory=Obj(id=4, category=Obj(id=18, name="Game")),
        auto=False,
        price=99,
        currency=enums.Currency.RUB,
    )
    w.c["products"] = {}
    w.db.set("catalog_v2", catalog.snapshot([lot]))
    w.db.set("catalog", now())
    key = catalog.listings(w.db)[0]["key"]
    assert catalog.bind(w.c, w.db, key, True) is None
    w.db.set("run", 0)
    ui = Dashboard(w.c, w.db, telebot.TeleBot("1234:" + "A" * 35, threaded=False))
    assert key in ui.page("lots")[1].to_json()
    assert (
        "Привязать" in ui.page("lot:" + key)[0]
        or "bind:" in ui.page("lot:" + key)[1].to_json()
    )
    ui.page("raise:" + key)
    assert 18 in catalog.categories(w.c, w.db)
    ui.page("lower:" + key)
    ui.page("bind:" + key)
    assert "fp842" in catalog.products(w.c, w.db)
    w.db.add("fp842", ["pass123"])
    assert not catalog.unbind(w.db, "fp842")
    w.db.set("run", 1)
    w.sync()
    assert state(w) == "done" and w.db.count("fp842") == 0
    assert 18 not in catalog.categories(w.c, w.db)
    w.db.set("run", 0)
    assert catalog.unbind(w.db, "fp842")


def test_duplicate_binding(w):
    import catalog

    lot = Obj(
        title="Code",
        id=842,
        subcategory=Obj(id=4, category=Obj(id=18, name="Game")),
        auto=False,
        price=99,
        currency=enums.Currency.RUB,
    )
    w.db.set("catalog_v2", catalog.snapshot([lot, lot]))
    w.db.set("run", 0)
    key = catalog.listings(w.db)[0]["key"]
    assert not catalog.bind(w.c, w.db, key, True)
    lot.auto = True
    w.db.set("catalog_v2", catalog.snapshot([lot]))
    assert not catalog.bind(w.c, w.db, key, True)
    assert not catalog.bind(w.c, w.db, catalog.listings(w.db)[0]["key"], True)


def test_ordered_drafts(w):
    bot = Mock()
    ui = Dashboard(w.c, w.db, bot)
    ui.page("add:test")
    ui.message(Obj(message_id=3, text="key3\nkey4"))
    assert w.db.count("test") == 2
    assert "key3" not in str(bot.send_message.call_args)
    button = "commit:" + ui.draft[0]
    ui.page(button)
    assert w.db.count("test") == 4
    assert "устарел" in ui.page(button)[0]


@pytest.mark.parametrize("changed", [True, False])
def test_inbox(w, changed):
    ui = Dashboard(w.c, w.db, Mock())
    chat = Obj(
        interlocutor_id=10,
        id=873,
        node_name="users-10-42",
        node_msg_id=5,
        name="<Alex>",
        last_message_type=enums.MessageTypes.NON_SYSTEM,
        last_message_text="Hello",
        unread=True,
        last_by_bot=False,
        last_by_vertex=False,
    )
    w.fp.request_chats.return_value = [chat]
    ui.page("listen")
    notify = Mock()
    ui.inbox.sync(w.fp, notify)
    ui.inbox.sync(w.fp, notify)
    notify.assert_called_once()
    assert "&lt;Alex&gt;" in notify.call_args.args[0]
    for _ in range(2):
        ui.page("reply:873-5")
        ui.message(Obj(text="Hi"))
        ui.page("commit:" + ui.draft[0])
    if changed:
        chat.node_msg_id += 1
    ui.inbox.sync(w.fp, notify)
    if changed:
        w.fp.send_message.assert_not_called()
    else:
        w.fp.send_message.assert_called_once_with(873, "Hi", interlocutor_id=10)


def test_auth_real_dispatch(w):
    from telebot.types import Update

    bot = telebot.TeleBot("1234:" + "A" * 35, threaded=False, parse_mode="HTML")
    Dashboard(w.c, w.db, bot)
    bot.send_message = Mock()
    for user in (123, 77):
        payload = {
            "update_id": user,
            "message": {
                "chat": {"id": user, "type": "private"},
                "message_id": 1,
                "date": 100,
                "from": {"id": user, "is_bot": False, "first_name": "Admin"},
                "text": "/start",
            },
        }
        bot.process_new_updates([Update.de_json(payload)])
    bot.send_message.assert_called_once()
    assert bot.send_message.call_args.args[0] == 77


def test_consistent_backup(w, tmp_path):
    from admin import backup

    w.sync()
    file = backup(w.db.path, tmp_path / "backup")
    copy = Store(file)
    assert copy.get("run") == "0" and w.db.get("run") == "1"
    assert copy.count("test") == 1
    assert copy.rows("SELECT state FROM sales")[0][0] == "done"
    assert file.stat().st_mode & 0o077 == 0


def test_interrupted_delivery(w):
    w.db.ingest(w.fp.get_sales.return_value[1], 42)
    assert w.db.reserve("ABC", "test", 1, None) == ["key1"]
    db = Store(w.db.path)
    assert db.recover()[0][0] == "ABC"
    assert db.recover() == []
    w.sync()
    w.fp.send_message.assert_not_called()
    assert state(w) == "unknown" and db.count("test") == 1


def test_paused_alert_once(w):
    w.db.set("run", 0)
    w.sync()
    w.sync()
    w.notify.assert_called_once_with("ABC")


def test_redirect_policy():
    from shop import check_location

    r = Obj(
        is_redirect=True,
        url="https://funpay.com/",
        headers={"location": "https://example.net/"},
        request=Obj(method="GET"),
    )
    with pytest.raises(ValueError):
        check_location(r)
    r.headers["location"] = "/en/"
    assert check_location(r) is r
    r.request.method = "POST"
    with pytest.raises(ValueError):
        check_location(r)


def test_weekly_report(w):
    from dashboard import report_text

    w.sync()
    w.db.rows(
        "INSERT INTO sales(id,sku,state,currency,created,price) VALUES('DEF','day','done','USD',strftime('%s','now'),50)"
    )
    w.db.rows(
        "INSERT INTO sales(id,sku,state,currency,created,price) VALUES('H','old','done','USD',1,5000)"
    )
    text = report_text(w.db, 7)
    assert "99.00 RUB" in text and "50.00 USD" in text and "5000" not in text
    assert "█" in text


def test_supplier_timeout_no_double_spend(w, monkeypatch):
    w.c["panels"]["a"] = dict(url="https://panel.example/api/v2", key="test")
    w.c["products"]["test"].update(
        panel="a",
        service=2,
        units=10,
        limit=20,
        field="player",
        hosts=["target.example"],
    )
    w.fp.get_order.return_value.player = "https://target.example/page"
    post = Mock(side_effect=TimeoutError)
    monkeypatch.setattr("requests.post", post)
    w.sync()
    w.sync()
    post.assert_called_once()
    assert state(w) == "unknown"


def test_cooldown_survives_restart(w):
    from shop import now

    err = ValueError()
    err.wait_time = 9500
    w.fp.raise_lots.side_effect = err
    w.sync()
    assert w.db.rows("SELECT due FROM boosts")[0][0] >= now() + 9500
    w.db = Store(w.db.path)
    w.sync()
    w.fp.raise_lots.assert_called_once()


def test_kosell_limit(w, monkeypatch):
    w.c["panels"]["kosell"] = {"key": "fake"}
    w.c["products"]["test"].update(
        panel="kosell", product_id=7, hours=2, limit=4, currency="RUB", max_price=100
    )
    w.fp.get_order.return_value.amount = 3
    req = Mock()
    monkeypatch.setattr("requests.request", req)
    w.sync()
    assert state(w) == "review"
    req.assert_not_called()


@pytest.mark.parametrize("scenario", ["ok", "low", "timeout", "sandbox"])
def test_reloadly(w, scenario, monkeypatch):
    w.fp.get_order.return_value.amount = 1
    w.c["panels"]["reloadly"] = dict(
        mode="sandbox" if scenario == "sandbox" else "live", email="example@example.org"
    )
    w.c["products"]["test"].update(
        panel="reloadly",
        product_id=7,
        country="US",
        face=10,
        face_currency="USD",
        currency="USD",
        max_price=11,
    )
    w.db.set("currency:reloadly", "USD")
    w.db.set("floor:reloadly", "500")
    card = dict(
        productId=7, quantity=1, countryCode="US", unitPrice=10, currencyCode="USD"
    )
    call = Mock(
        side_effect=[
            dict(
                productId=7,
                denominationType="FIXED",
                country={"isoName": "US"},
                senderCurrencyCode="USD",
                recipientCurrencyCode="USD",
                fixedRecipientToSenderDenominationsMap={"10.00": 10},
                senderFee=0,
            ),
            dict(currencyCode="USD", balance=15 if scenario == "low" else 20),
            TimeoutError()
            if scenario == "timeout"
            else dict(
                transactionId=22,
                amount=10,
                product=card,
                currencyCode="USD",
                customIdentifier="fp-42-ABC",
                status="SUCCESSFUL",
            ),
            [dict(cardNumber="sample-secret")],
        ]
    )
    monkeypatch.setattr("supplier.client", Mock(return_value=call))
    w.sync()
    w.sync()
    assert (
        state(w)
        == {"low": "review", "timeout": "unknown", "ok": "done", "sandbox": "review"}[
            scenario
        ]
    )
    assert w.fp.send_message.call_count == int(scenario == "ok")
    assert sum(a.args[0] == "/orders" for a in call.call_args_list) == int(
        scenario in ("ok", "timeout")
    )
    assert b"sample-secret" not in w.db.path.read_bytes()


def test_extend_once(w, monkeypatch):
    import kosell
    import renewals

    w.c["panels"]["kosell"] = {}
    p = w.c["products"]["test"]
    p.update(
        panel="kosell",
        product_id=7,
        currency="RUB",
        renewal=dict(
            price=99, template=1, hours=1, max_price=50, title="Extra", stock=5
        ),
    )
    for k in ("inbox", "commands"):
        w.db.set(k, 1)
    w.fp.currency = enums.Currency.RUB
    renewals.prepare(w.c, w.db, w.fp)
    w.db.rows("UPDATE uploads SET state='done',lot='12'")
    w.db.rows(
        "INSERT INTO sales(id,buyer,state,provider,sku,external) VALUES('BASE',10,'done','kosell','test','uid')"
    )
    order = w.fp.get_order.return_value
    order.id = "BASE"

    def call(panel, path, *args):
        if path == "rental/active":
            return [
                dict(
                    rental_uid="uid",
                    product_id=7,
                    status="active",
                    time_remaining_seconds=999,
                )
            ]
        if path.endswith("price"):
            return dict(hours=1, product_id=7, total_rub=40)
        return dict(
            success=True, rental_uid="uid", hours_added=1, price_paid=40, currency="RUB"
        )

    mock = Mock(side_effect=call)
    monkeypatch.setattr(kosell, "call", mock)
    assert "offer?id=12" in renewals.link(w.c, w.db, w.fp, 10, "BASE")
    from copy import copy

    paid = copy(order)
    paid.id = "ABC"
    paid.amount = 1
    paid.short_description = "Extra"
    w.fp.get_order.side_effect = lambda oid: paid if oid == "ABC" else order
    w.sync()
    w.sync()
    assert w.db.rows("SELECT state FROM sales WHERE id='ABC'")[0][0] == "done"
    assert sum(a.args[1].endswith("extend-once") for a in mock.call_args_list) == 1


def test_read_backoff_restarts_without_reissuing(w):
    w.fp.get_order.side_effect = TimeoutError
    w.sync()
    w.db = Store(w.db.path)
    w.sync()
    w.fp.get_order.assert_called_once()
    assert state(w) == "new" and w.db.count("test") == 2
    w.db.rows("UPDATE order_reads SET due=0")
    w.fp.get_order.side_effect = None
    w.sync()
    w.sync()
    assert state(w) == "done" and not w.db.rows("SELECT * FROM order_reads")
    w.fp.send_message.assert_called_once()


def test_read_exhaustion_and_operator_retry(w):
    w.fp.get_order.side_effect = TimeoutError
    for _ in range(4):
        w.db.rows("UPDATE order_reads SET due=0")
        w.sync()
    assert state(w) == "review" and w.db.count("test") == 2
    w.fp.send_message.assert_not_called()
    w.fp.get_order.side_effect = None
    Dashboard(w.c, w.db, Mock()).page("queue:ABC")
    w.sync()
    w.fp.send_message.assert_called_once()


def test_manual_resolution_during_read_wins(w):
    def resolve(oid):
        w.db.rows("UPDATE sales SET state='manual' WHERE id=?", oid)
        return Obj(status=Obj(name="CLOSED"))

    w.fp.get_order.side_effect = resolve
    w.sync()
    assert state(w) == "manual"
    w.fp.send_message.assert_not_called()


def test_same_renewal_titles_are_scoped_by_section(w):
    import renewals

    w.db.set("inbox", 1)
    w.db.set("commands", 1)
    w.fp.currency = enums.Currency.RUB
    for i in [1, 2]:
        w.c["products"][str(i)] = dict(
            section=i,
            currency="RUB",
            product_id=i,
            renewal=dict(price=25, template=i, title="Продление", hours=1, stock=2),
        )
    renewals.prepare(w.c, w.db, w.fp)
    renewals.prepare(w.c, Store(w.db.path), w.fp)
    assert len(w.db.rows("SELECT * FROM uploads")) == 2
    w.db.rows("UPDATE uploads SET state='done',lot=100+section")
    for i in [1, 2]:
        assert renewals.listing(w.db, w.c["products"][str(i)], "RUB")[1] == str(100 + i)
    w.c["products"]["1"]["renewal"]["hours"] = 3
    with pytest.raises(ValueError):
        renewals.listing(w.db, w.c["products"]["1"], "RUB")


def test_extension_intent_consumed_once(w):
    import time

    w.db.ingest(w.fp.get_sales.return_value[1], 42)
    key = "extend:10:test"
    token = f"BASE:{int(time.time()) + 1800}"
    w.db.set(key, token)
    w.db.set("bind:" + key, "12:3")
    with pytest.raises(ValueError):
        w.db.reserve("ABC", "test", 1, "extension", renewal=(key, token, "wrong"))
    assert state(w) == "new" and w.db.get(key) == token
    assert (
        w.db.reserve("ABC", "test", 1, "extension", renewal=(key, token, "12:3")) == []
    )
    assert not w.db.get(key) and not w.db.get("bind:" + key)
    w.db.recover()
    assert state(w) == "unknown"


def test_checkup_is_local_and_no_stock_secrets(w):
    ui = Dashboard(w.c, w.db, Mock())
    w.db.rows("INSERT INTO sales(id,state) VALUES('XYZ','unknown')")
    text, kb = ui.page("check")
    assert "Без подтверждения" in text and "attention" in kb.to_json()
    assert "item:test" in kb.to_json()
    assert "key1" not in text and "key1" not in kb.to_json()
    assert not w.fp.mock_calls and not ui.bot.send_message.called
