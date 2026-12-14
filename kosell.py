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
    if response.status_code == 429:
        delay = response.headers.get("Retry-After", "60")
        raise Wait(max(30, int(delay)) if delay.isdecimal() else 300)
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
    return data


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


class InactiveRental(Exception):
    pass


def rental_code(panel, uid, db):
    from datetime import UTC, datetime
    from time import time

    if not re.fullmatch("[a-zA-Z0-9_-]{1,128}", uid):
        raise InactiveRental
    if time() < float(db.get("kosell_code_after", 0)):
        return "KOSell просит подождать. Повторите запрос позднее."
    active = call(panel, "rental/active")
    rental = next((x for x in active if x["rental_uid"] == uid), None)
    if (
        not rental
        or rental["status"].lower() != "active"
        or rental["time_remaining_seconds"] <= 0
        or datetime.fromisoformat(rental["expires_at"]) <= datetime.now(UTC)
    ):
        raise InactiveRental
    try:
        data = call(panel, f"rental/{uid}/code")
    except Wait as exc:
        db.set("kosell_code_after", int(time()) + exc.seconds)
        return f"KOSell просит подождать {exc.seconds} с."
    ttl = data.get("expires_in")
    if (
        not data.get("success")
        or not re.fullmatch("[A-Z0-9]{5}", data.get("code") or "")
        or not isinstance(ttl, int)
        or ttl < 6
    ):
        db.set(
            "kosell_code_after",
            int(time()) + max(30, int(data.get("retry_after") or 0)),
        )
        return "Свежий код сейчас недоступен. Запросите ещё раз через минуту."
    return f"Steam Guard · {data['code']}\nПри выдаче оставалось {ttl} с. Не передавайте код другим людям."


class Wait(Exception):
    def __init__(self, seconds):
        self.seconds = seconds
