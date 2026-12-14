"""Supplier wallet controls and Reloadly fixed-value gift cards."""

import re
from decimal import Decimal

import finance


def money(value):
    v = Decimal(str(value))
    if not v.is_finite() or v < 0:
        raise ValueError("amount")
    return v


def validate(panel):
    if panel["mode"] not in ("sandbox", "live") or not panel["client_id"].strip():
        raise ValueError("reloadly")
    if panel["mode"] == "live" and (
        panel.get("confirm") != "I_ACCEPT_CARD_PURCHASES"
        or not re.fullmatch(r"[^@\s]+@[^@\s]+", panel["email"])
    ):
        raise ValueError("reloadly live")


def client(panel):
    import requests

    base = (
        "https://giftcards"
        + ("-sandbox" if panel["mode"] == "sandbox" else "")
        + ".reloadly.com"
    )
    auth = requests.post(
        "https://auth.reloadly.com/oauth/token",
        json={
            "grant_type": "client_credentials",
            "client_id": panel["client_id"],
            "client_secret": panel["key"],
            "audience": base,
        },
        timeout=12,
        allow_redirects=False,
    )
    if auth.status_code != 200:
        raise ValueError("authentication")
    headers = {
        "Authorization": "Bearer " + auth.json()["access_token"],
        "Accept": "application/com.reloadly.giftcards-v1+json",
    }

    def call(path, payload=None):
        response = requests.request(
            "GET" if payload is None else "POST",
            base + path,
            headers=headers,
            json=payload,
            timeout=18,
            allow_redirects=False,
        )
        if response.status_code not in (200, 201):
            raise ValueError("supplier")
        return response.json()

    return call


def check_limit(db, name, currency, balance, cost):
    floor = int(db.get("floor:" + name, 0))
    if not floor:
        return
    if currency != db.get("currency:" + name) or money(cost) <= 0:
        raise ValueError("currency or price")
    if money(balance) - money(cost) < Decimal(floor) / 100:
        raise LowBalance


class LowBalance(Exception):
    pass


def preflight(db, panels, rule, qty, api):
    name = rule["panel"]
    panel = panels[name]
    if name == "reloadly":
        if qty != 1 or panel["mode"] != "live":
            raise ValueError("sandbox or quantity")
        call = client(panel)
        info = call("/products/" + str(rule["product_id"]))
        currency = info["senderCurrencyCode"]
        if (
            info["productId"] != rule["product_id"]
            or info["denominationType"] != "FIXED"
            or info["country"]["isoName"] != rule["country"]
            or info["recipientCurrencyCode"] != rule["face_currency"]
            or currency != rule["currency"]
        ):
            raise ValueError("mismatch")
        rates = info["fixedRecipientToSenderDenominationsMap"]
        if isinstance(rates, list):
            rates = {k: v for m in rates for k, v in m.items()}
        (price,) = [money(v) for k, v in rates.items() if money(k) == rule["face"]]
        cost = (
            price
            + money(info["senderFee"])
            + price * money(info.get("senderFeePercentage", 0)) / 100
        )
        wallet = call("/accounts/balance")
        if (
            wallet["currencyCode"] != currency
            or price <= 0
            or cost > money(rule["max_price"])
            or money(wallet["balance"]) < cost
        ):
            raise LowBalance
        check_limit(db, name, currency, wallet["balance"], rule["max_price"])
        return call
    if not int(db.get("floor:" + name, 0)):
        return
    if name == "kosell":
        import kosell

        currency = rule["currency"]
        wallet = kosell.call(panel, "account/balance")
        check_limit(
            db, name, currency, wallet["balance_" + currency.lower()], rule["max_price"]
        )
    else:
        wallet = api(panel, "balance")
        if wallet["currency"] != rule["cost_currency"]:
            raise ValueError("currency")
        check_limit(
            db,
            name,
            wallet["currency"],
            wallet["balance"],
            money(rule["unit_cost"]) * qty,
        )


def purchase(call, panel, rule, oid, db):
    reference = "fp-" + db.get("account") + "-" + oid
    result = call(
        "/orders",
        dict(
            productId=rule["product_id"],
            countryCode=rule["country"],
            quantity=1,
            unitPrice=rule["face"],
            customIdentifier=reference,
            senderName="Pulse",
            recipientEmail=panel["email"],
        ),
    )
    product = result["product"]
    tx = str(result["transactionId"])
    if (
        result["status"] != "SUCCESSFUL"
        or result["customIdentifier"] != reference
        or not tx.isdecimal()
        or product["productId"] != rule["product_id"]
        or product["countryCode"] != rule["country"]
        or product["quantity"] != 1
        or money(product["unitPrice"]) != rule["face"]
        or product["currencyCode"] != rule["face_currency"]
        or result["currencyCode"] != rule["currency"]
    ):
        raise ValueError("receipt")
    db.rows("UPDATE sales SET external=? WHERE id=?", tx, oid)
    finance.provider_cost(db, oid, result["amount"], result["currencyCode"])
    data = call(f"/orders/transactions/{tx}/cards")
    if isinstance(data, list):
        (data,) = data
    code = data["cardNumber"]
    pin = data.get("pinCode")
    if not isinstance(code, str) or not code.strip() or len(code) > 256:
        raise ValueError("card")
    return tx, code + ("\nPIN · " + str(pin) if pin is not None and pin != "" else "")
