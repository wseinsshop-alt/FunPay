"""KOSell API v1. Only GET operations may be attempted again."""

import re

import requests


def call(panel, path, body=None, key=None):
    headers = {"X-API-Key": panel["key"]}
    if key:
        headers["Idempotency-Key"] = key
    response = requests.request(
        "POST" if body else "GET",
        "https://www.kosell.store/api/v1/" + path,
        headers=headers,
        json=body,
        timeout=20,
        allow_redirects=False,
    )
    if response.status_code not in (200, 201):
        raise ValueError("KOSell")
    return response.json()


def rent(panel, p, qty, oid):
    data = call(
        panel,
        "rental/rent-capped",
        dict(
            product_id=p["product_id"],
            duration_hours=p["hours"] * qty,
            currency=p["currency"],
            max_price=p["max_price"],
            verify_before_issue=True,
        ),
        "funpay-" + oid,
    )
    uid = data["rental_uid"]
    if (
        not re.fullmatch("[a-zA-Z0-9_-]{1,128}", uid)
        or data["product_id"] != p["product_id"]
        or data["duration_hours"] != qty * p["hours"]
    ):
        raise ValueError("invalid rental")
    return uid


def delivery(panel, uid):
    status = call(panel, "rental/delivery/" + uid)
    if (
        status["rental_uid"] != uid
        or status["refunded"] is not False
        or status["state"] == "failed"
    ):
        raise ValueError("unavailable")
    if status["state"] in ("queued", "checking"):
        return None
    if status["state"] != "ready":
        raise ValueError("invalid status")
    data = call(panel, f"rental/{uid}/credentials")
    if not data["steam_login"] or not data["steam_password"]:
        raise ValueError("empty delivery")
    return [data["steam_login"], data["steam_password"]]
