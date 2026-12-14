"""Simulate FunPay at the HTTP boundary so API parsing is covered too."""

import json
from html import escape
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs

import requests
from FunPayAPI import Account, enums

from shop import Store, Worker

SALES = """<body data-app-data='{"locale":"ru"}'>
<div class="user-link-name">Store</div>
<h1 class="page-header page-header-no-hr">Мои продажи</h1>
<a class="tc-item info">
<div class="tc-order">#ABCDEF12</div>
<div class="order-desc"><div>Pass</div></div>
<div class="tc-price">200 ₽</div>
<div class="media-user-name"><span data-href="/users/10/">Buyer</span></div>
<div class="text-muted">Test</div>
<div class="tc-date-time">сегодня, 10:00</div>
</a></body>"""


def response(body):
    r = requests.Response()
    r.status_code = 200
    r._content = (body if isinstance(body, str) else json.dumps(body)).encode()
    return r


def test_full_cycle(tmp_path, monkeypatch):
    messages = []

    def exchange(self, request, **kwargs):
        if request.url.endswith("/api/account/get"):
            return response(
                {
                    "status": "SUCCESS",
                    "data": {
                        "username": "Seller",
                        "user_id": 42,
                        "currency": "RUB",
                        "session": {"csrf_token": "test"},
                    },
                }
            )
        if "/orders/trade?" in request.url:
            return response(SALES)
        if request.url.endswith("/api/orders/get"):
            assert json.loads(request.body)["order_uids"] == ["ABCDEF12"]
            order = dict(
                order_uid="ABCDEF12",
                section=dict(type_id="lot", local_id=4),
                buyer=dict(user_id=10),
                seller=dict(user_id=42),
                currency="RUB",
                amount="200",
                status="paid",
                chat=dict(node_name="users-10-42"),
                type_data=dict(
                    amount="2",
                    fields=dict(
                        summary=dict(
                            name="Title", field_type_id=1, value={"ru": "Pass"}
                        )
                    ),
                ),
            )
            return response({"status": "SUCCESS", "data": {"ABCDEF12": order}})
        if request.url.endswith("/runner/"):
            action = json.loads(parse_qs(request.body)["request"][0])
            assert action["action"] == "chat_message"
            target = action["data"]["node"]
            content = action["data"]["content"]
            messages.append((target, content))
            html = (
                '<div class="chat-msg-text">'
                + escape(content).replace("\n", "<br>")
                + "</div>"
            )
            data = dict(
                node=dict(id=19, name=target, silent=False),
                messages=[dict(id=111, html=html)],
            )
            return response(
                dict(
                    response={"ok": True},
                    objects=[dict(type="chat_node", tag="one", data=data)],
                )
            )
        raise AssertionError("unexpected endpoint")

    monkeypatch.setattr(requests.Session, "send", exchange)
    fp = Account("test", "UA", locale="ru", max_retries=0, wait_on_429=False).get(
        load_catalog=False
    )
    fp.get_subcategory = Mock(
        return_value=SimpleNamespace(id=4, type=enums.SubCategoryTypes.COMMON)
    )
    db = Store(tmp_path / "db")
    db.ingest([], 42)
    db.add("pass", ["code1", "code2"])
    db.set("run", 1)
    w = Worker(
        {"products": {"pass": {"section": 4, "title": "Pass"}}, "categories": []},
        db,
        Mock(),
    )
    w.fp = fp
    w.sync()
    w.sync()
    assert len(messages) == 1
    assert messages[0][0] == "users-10-42" and messages[0][1].endswith("code1\ncode2")
    assert db.rows("SELECT state FROM sales")[0][0] == "done"
