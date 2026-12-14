import re
import tomllib
from urllib.parse import urlsplit

import finance
import payout
import supplier


def positive(n):
    return type(n) is int and n > 0


def valid_url(value, hosts=None):
    if not isinstance(value, str) or len(value) > 1500 or re.search(r"[\s\\]", value):
        return False
    try:
        u = urlsplit(value)
        return bool(
            u.scheme == "https"
            and u.hostname
            and not u.username
            and not u.password
            and u.port in (None, 443)
            and (hosts is None or u.hostname in hosts)
        )
    except ValueError:
        return False


def read(path):
    with open(path, "rb") as f:
        c = tomllib.load(f)
    if (
        not positive(c["owner"])
        or not re.fullmatch(r"\d+:[\w-]{25,}", c["token"])
        or not c["golden_key"].strip()
        or not c["user_agent"].strip()
    ):
        raise ValueError("credentials")
    if (
        not positive(c["interval"])
        or c["interval"] < 30
        or not all(positive(i) for i in c["categories"])
    ):
        raise ValueError("schedule")
    for key, minimum in (
        ("chat_interval", 30),
        ("publish_interval", 60),
        ("request_gap", 3),
    ):
        if key in c and (not positive(c[key]) or c[key] < minimum):
            raise ValueError("schedule")
    for name, p in c.setdefault("panels", {}).items():
        if not re.fullmatch("[a-zA-Z0-9_-]{1,24}", name) or not p["key"].strip():
            raise ValueError("provider")
        if name == "reloadly":
            supplier.validate(p)
            continue
        if name == "kosell":
            continue
        if not valid_url(p["url"]) or not p["key"].strip():
            raise ValueError("panel")
    for name in ("reviews", "answers"):
        for key, value in c.get(name, {}).items():
            if (
                not key.strip()
                or (name == "reviews" and key not in {"1", "2", "3", "4", "5"})
                or not isinstance(value, str)
                or not 1 <= len(value.strip()) <= 1000
            ):
                raise ValueError("answer")
    if "assistant" in c:
        ai = c["assistant"]
        keys = ai.get("keys", [ai.get("key", "")])
        if (
            not isinstance(keys, list)
            or not 1 <= len(keys) <= 20
            or not all(
                isinstance(k, str) and k.strip() and not re.search(r"\s", k)
                for k in keys
            )
            or len(keys) != len(set(keys))
            or ("key" in ai and "keys" in ai)
            or not ai["guide"].strip()
            or not positive(ai.get("daily_limit", 50))
        ):
            raise ValueError("assistant")
        ai["keys"] = keys
    seen = set()
    lots = set()
    for sku, p in c.setdefault("products", {}).items():
        pair = (p["section"], p["title"].strip())
        if (
            not re.fullmatch("[a-zA-Z0-9_-]{1,24}", sku)
            or not positive(pair[0])
            or not pair[1]
            or pair in seen
            or not positive(p.get("low", 3))
        ):
            raise ValueError("product")
        seen.add(pair)
        if "fee_percent" in p and finance.cents(p["fee_percent"]) > 10000:
            raise ValueError("fee")
        if "unit_cost" in p:
            p.setdefault("cost_currency", "RUB")
            finance.cents(p["unit_cost"])
            if p.get("cost_currency") not in ("RUB", "USD", "EUR"):
                raise ValueError("cost")
        if "lot" in p:
            if "panel" in p or not positive(p["lot"]) or p["lot"] in lots:
                raise ValueError("lot")
            lots.add(p["lot"])
        if "renewal" in p:
            r = p["renewal"]
            pair = (p["section"], r["title"])
            if (
                p.get("panel") != "kosell"
                or not re.fullmatch(r"[^\r\n]{1,100}", r["title"])
                or r["title"].strip() != r["title"]
                or pair in seen
                or not all(
                    positive(r[k])
                    for k in ("price", "template", "hours", "max_price", "stock")
                )
                or r["hours"] > 8760
            ):
                raise ValueError("renewal")
            seen.add(pair)
        if p.get("panel") == "reloadly":
            if (
                "reloadly" not in c["panels"]
                or not all(positive(p[k]) for k in ("product_id", "face", "max_price"))
                or not re.fullmatch("[A-Z]{2}", p["country"])
                or not all(
                    re.fullmatch("[A-Z]{3}", p[k])
                    for k in ("face_currency", "currency")
                )
            ):
                raise ValueError("gift card")
            continue
        if p.get("panel") == "kosell":
            if (
                "kosell" not in c["panels"]
                or not all(
                    positive(p[k])
                    for k in ("product_id", "hours", "limit", "max_price")
                )
                or not p["hours"] <= p["limit"] <= 8760
                or p["currency"] not in ("RUB", "USD")
            ):
                raise ValueError("rental")
            continue
        if "panel" in p:
            if (
                p["panel"] not in c["panels"]
                or not all(positive(p[k]) for k in ("service", "units", "limit"))
                or not p["field"]
                or not isinstance(p["hosts"], list)
                or not p["hosts"]
            ):
                raise ValueError("service")
    if "payout" in c:
        payout.validate(c["payout"])
    return c
