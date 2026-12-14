"""One FunPay request budget shared by the worker's HTTP operations."""

import time
from email.utils import parsedate_to_datetime

from FunPayAPI.common.exceptions import RateLimitedError


def wait_seconds(header):
    try:
        if header.isdecimal():
            return max(300, int(header))
        return max(
            300, int(parsedate_to_datetime(header).timestamp() - time.time()) + 1
        )
    except (TypeError, ValueError, OverflowError):
        return 900


def install(fp, db, gap):
    send = fp.session.send

    def paced(request, **kw):
        remaining = float(db.get("fp_after", 0)) - time.time()
        if remaining > 0:
            raise RateLimitedError("FunPay", "all", remaining)
        wait = float(db.get("fp_last", 0)) + gap - time.time()
        if wait > 0:
            time.sleep(min(wait, gap))
        started = time.time()
        db.set("fp_last", started)
        db.rows(
            "INSERT INTO meta(k,v) VALUES (?,1) ON CONFLICT(k) DO UPDATE SET v=CAST(v AS INTEGER)+1",
            f"calls:{int(started) // 3600}",
        )
        result = send(request, **kw)
        if result.status_code == 429:
            delay = wait_seconds(result.headers.get("Retry-After", ""))
            db.set("fp_after", int(time.time()) + delay + 1)
            db.alert(
                "system",
                f"⏸ FunPay ограничил запросы. Пауза не менее {delay} секунд.",
                "status",
            )
        return result

    fp.session.send = paced
