from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as Obj
from unittest.mock import Mock

import pytest
from FunPayAPI import enums, types

import notices
import pacing
import publishing as pub
import support
from dashboard import Dashboard
from inbox import Preview
from shop import Store, now


@pytest.fixture
def db(tmp_path):
    d = Store(tmp_path / "pulse.sqlite")
    for key in ("run", "publish", "commands", "reviews", "guard", "ai", "inbox"):
        d.set(key, 1)
    d.set("account", 42)
    return d


@pytest.fixture
def fp():
    f = Mock(id=42, currency=enums.Currency.RUB)
    sub = Obj(id=17, type=enums.SubCategoryTypes.COMMON)
    f.get_my_subcategory_lots.return_value = [Obj(id=9, title="Original")]
    f.get_subcategory.return_value = sub
    f.get_lot_fields.return_value = types.LotFields(
        9,
        {
            "node_id": "17",
            "secrets": "private",
            "fields[payment_msg][ru]": "private",
            "fields[platform]": "PC",
            "fields[images]": "4",
            "auto_delivery": "on",
        },
        sub,
        enums.Currency.RUB,
    )
    f.method.return_value.content = b'<form class="form-offer-editor"><input name="node_id" value="17"><input name="price" value=""></form>'
    return f


def queue(db, template=9):
    return pub.enqueue(db, 17, template, pub.parse('Game;19,99;2;"Text; ok"'), "RUB")


@pytest.mark.parametrize(
    "bad",
    [
        "Title;NaN;1;desc",
        "P;0;1;desc",
        "P;1;0;X",
        "P;1;2;x\np;3;2;y",
        "bad text",
        "A;1;2;",
    ],
)
def test_bad_csv(bad):
    with pytest.raises(ValueError):
        pub.parse(bad)


@pytest.mark.parametrize("template", [9, 0])
def test_new_lot(db, fp, template):
    assert queue(db, template) == 1 and queue(db, template) == 0
    pub.step(db, fp, Mock())
    fields = fp.save_lot.call_args.args[0].renew_fields().fields
    assert fields["offer_id"] == "0" and fields["node_id"] == "17"
    assert fields["price"] == "19.99" and fields["amount"] == 2
    assert fields["fields[desc][ru]"] == "Text; ok"
    assert "private" not in str(fields) and not fields["auto_delivery"]
    if template:
        assert fields["fields[platform]"] == "PC"
    db.rows("UPDATE uploads SET due=0")
    fp.get_my_subcategory_lots.return_value = [Obj(id=3, title=" game ")]
    pub.step(Store(db.path), fp, Mock())
    assert db.rows("SELECT state FROM uploads")[0][0] == "done"
    fp.save_lot.assert_called_once()


def test_lost_receipt(db, fp):
    queue(db)
    fp.save_lot.side_effect = TimeoutError
    pub.step(db, fp, Mock())
    assert db.rows("SELECT state FROM uploads")[0][0] == "probe"
    db.rows("UPDATE uploads SET due=0")
    fp.get_my_subcategory_lots.return_value = [Obj(id=3, title="Game")]
    pub.step(Store(db.path), fp, Mock())
    fp.save_lot.assert_called_once()
    assert db.rows("SELECT lot FROM uploads")[0][0] == "3"


def test_retry_when_absent(db, fp):
    queue(db)
    fp.save_lot.side_effect = [TimeoutError(), None]
    pub.step(db, fp, Mock())
    for _ in range(2):
        db.rows("UPDATE uploads SET due=0")
        pub.step(Store(db.path), fp, Mock())
    assert fp.save_lot.call_count == 2
    for _ in range(6):
        db.rows("UPDATE uploads SET due=0")
        pub.step(db, fp, Mock())
    assert db.rows("SELECT state FROM uploads")[0][0] == "blocked"
    assert fp.save_lot.call_count == 2


def test_paused_and_rate_limited(db, fp):
    queue(db)
    db.set("publish", 0)
    pub.step(db, fp, Mock())
    fp.get_my_subcategory_lots.assert_not_called()
    db.set("publish", 1)
    exc = RuntimeError()
    exc.status_code = 429
    exc.response = Obj(headers={"Retry-After": "700"})
    fp.get_my_subcategory_lots.side_effect = exc
    pub.step(db, fp, Mock())
    pub.step(db, fp, Mock())
    fp.get_my_subcategory_lots.assert_called_once()
    assert int(db.get("publish_after")) >= now() + 699


def test_full_telegram_import(db):
    bot = Mock()
    ui = Dashboard(dict(owner=1, products={}, panels={}), db, bot)
    ui.sections = {17: "Game · Keys"}
    ui.currency = "RUB"
    ui.page("upfind")
    ui.message(Obj(text="Game"))
    ui.page("upnew:17:0")
    bot.download_file.return_value = b"Key;19;2;A\nGift;20;3;B"
    ui.document(Obj(document=Obj(file_size=40, file_id="x")))
    assert not db.rows("SELECT * FROM uploads")
    ui.page("commit:" + ui.draft[0])
    assert len(db.rows("SELECT * FROM uploads")) == 2
    for key in ("uploads", "uprow:1", "automation", "notices", "alertoff:orders"):
        assert ui.page(key)[1].to_json()


def test_stock_race_last_item(db):
    db.add("one", ["final"])
    for oid in ("A", "B"):
        db.rows("INSERT INTO sales(id,state) VALUES(?,'new')", oid)
    with ThreadPoolExecutor(2) as pool:
        out = list(pool.map(lambda oid: db.reserve(oid, "one", 1, None), ["A", "B"]))
    assert out.count(["final"]) == 1 and out.count(None) == 1
    db = Store(db.path)
    db.recover()
    db.recover()
    assert db.count("one") == 0
    assert len(db.rows("SELECT * FROM notices WHERE topic='issues'")) == 2
    assert db.reserve("A", "one", 1, None) is None
    assert db.reserve("B", "one", 1, None) is None


def test_persistent_alert(db):
    db.alert("issues", "problem")
    ui = Obj(db=db, send=Mock(side_effect=TimeoutError))
    notices.send_next(ui)
    assert db.rows("SELECT attempts FROM notices")[0][0] == 1
    db.rows("UPDATE notices SET due=0")
    ui.db = Store(db.path)
    ui.send = Mock()
    notices.send_next(ui)
    ui.send.assert_called_once()
    assert not db.rows("SELECT * FROM notices")


def test_limit(db, fp):
    fp.session.send.return_value = Obj(status_code=429, headers={"Retry-After": "400"})
    pacing.install(fp, db, 5)
    fp.session.send(None)
    assert int(db.get("fp_after")) > now() + 395
    with pytest.raises(pub.exceptions.RateLimitedError):
        fp.session.send(None)


def test_ai_keys(db, monkeypatch):
    cfg = {
        "products": {},
        "assistant": {
            "keys": ["bad_key", "good_key"],
            "guide": "guide",
            "daily_limit": 2,
        },
    }
    ok = Mock(status_code=200)
    ok.json.return_value = {
        "status": "completed",
        "output": [
            dict(
                type="message",
                content=[dict(type="output_text", text="Откройте раздел заказов.")],
            )
        ],
    }
    post = Mock(side_effect=[Mock(status_code=401), ok])
    monkeypatch.setattr("requests.post", post)
    assert "заказов" in support.assistant(cfg, db, "Как получить товар?", None)
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer good_key"
    assert "good_key" not in str([dict(r) for r in db.rows("SELECT * FROM notices")])
    assert support.assistant(cfg, db, "Как забрать?", None) is None
    assert post.call_count == 2


def test_ai_no_quota_bypass(db, monkeypatch):
    post = Mock(return_value=Mock(status_code=429, headers={"Retry-After": "400"}))
    monkeypatch.setattr("requests.post", post)
    for _ in range(2):
        assert support.ask_ai({"keys": ["a", "b"]}, db, {}) is None
    post.assert_called_once()
    assert int(db.get("ai_after")) >= now() + 399


def test_exception_notifications(db):
    assert {k for k in notices.TOPICS if notices.enabled(db, k)} == {
        "issues",
        "stock",
        "system",
        "ai",
    }


@pytest.mark.parametrize("fails", [False, True])
def test_auto_command(db, fp, fails, monkeypatch):
    msg = Preview(10, 11, "Bob", "!статус", 333)
    db.rows("INSERT INTO sales(id,buyer,state) VALUES('ORDER',10,'done')")
    latest = Obj(
        id=333,
        author_id=10,
        by_bot=False,
        by_vertex=False,
        is_employee=False,
        is_autoreply=False,
        type=enums.MessageTypes.NON_SYSTEM,
        node_name="users-10-42",
        text="!статус",
    )
    fp.get_chats_histories.return_value = {11: [latest]}
    if fails:
        monkeypatch.setattr(support, "respond", Mock(side_effect=TimeoutError))

    def report(text, key):
        Dashboard.report(Obj(db=db), text, key)

    for _ in range(2):
        support.auto_chats({}, db, fp, {msg.key: msg}, report)
    if fails:
        fp.send_message.assert_not_called()
        alerts = db.rows("SELECT body FROM notices WHERE topic='issues'")
        assert len(alerts) == 1 and "node=11" in alerts[0][0]
        return
    fp.send_message.assert_called_once()
    assert "ORDER" in fp.send_message.call_args.args[1]
    assert "ORDER" not in support.respond({}, db, fp, Obj(buyer=9), "!статус ORDER")


@pytest.mark.parametrize(
    "status,buyer", [("PAID", 11), ("REFUNDED", 10), ("PARTIALLY_REFUNDED", 10)]
)
def test_guard_denied(db, fp, status, buyer, monkeypatch):
    db.rows(
        "INSERT INTO sales(id,buyer,state,provider,external) VALUES('ABC',10,'done','kosell','uid')"
    )
    fp.get_order.return_value = Obj(
        buyer_id=10,
        id="ABC",
        seller_id=42,
        chat_id="users-10-42",
        status=Obj(name=status),
    )
    request = Mock()
    monkeypatch.setattr("kosell.call", request)
    assert "не найдена" in support.respond({}, db, fp, Obj(buyer=buyer), "!Код #ABC")
    request.assert_not_called()


def test_guard_scoped_to_active_rental(db, fp, monkeypatch):
    db.rows(
        "INSERT INTO sales(id,buyer,state,provider,external) VALUES('ABC',10,'done','kosell','uid')"
    )
    fp.get_order.return_value = Obj(
        buyer_id=10,
        id="ABC",
        seller_id=42,
        chat_id="users-10-42",
        status=enums.OrderStatuses.PAID,
    )
    request = Mock(
        side_effect=[
            [
                dict(
                    rental_uid="uid",
                    status="active",
                    time_remaining_seconds=500,
                    expires_at="2099-01-01T00:00:00Z",
                )
            ],
            dict(success=True, code="FAKE1", expires_in=20),
        ]
    )
    monkeypatch.setattr("kosell.call", request)
    reply = support.respond(
        {"panels": {"kosell": {}}}, db, fp, Obj(buyer=10), "!Код ABC"
    )
    assert "FAKE1" in reply
    assert "FAKE1" not in db.path.read_bytes().decode("latin1")


@pytest.mark.parametrize(
    "stars,reply,expected", [(5, None, 1), (4, None, 1), (1, None, 0), (5, "thanks", 0)]
)
def test_reviews(db, fp, stars, reply, expected):
    fp.get_sales.return_value = (None, [])
    report = Mock()
    support.scan_reviews({}, db, fp, report)
    order = Obj(
        id="ABC",
        status=enums.OrderStatuses.CLOSED,
        seller_id=42,
        review=Obj(stars=stars, reply=reply, hidden=False),
    )
    fp.get_sales.return_value = (None, [order])
    fp.get_orders_by_ids.return_value = {"ABC": order}
    fp.get_order.return_value = order
    for _ in range(2):
        support.scan_reviews({}, db, fp, report)
    assert fp.send_review.call_count == expected
