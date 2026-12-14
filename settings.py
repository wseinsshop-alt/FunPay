import re
import tomllib
from urllib.parse import urlsplit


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
    for name, p in c.setdefault("panels", {}).items():
        if not re.fullmatch("[a-zA-Z0-9_-]{1,24}", name) or not p["key"].strip():
            raise ValueError("provider")
        if name == "kosell":
            continue
        if not valid_url(p["url"]) or not p["key"].strip():
            raise ValueError("panel")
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
        if "lot" in p:
            if "panel" in p or not positive(p["lot"]) or p["lot"] in lots:
                raise ValueError("lot")
            lots.add(p["lot"])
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
    return c
