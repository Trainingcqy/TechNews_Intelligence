"""In-memory API rate limiting."""

from __future__ import annotations

import os
import time
from threading import Lock

from cachetools import TTLCache
from fastapi import HTTPException

RATE_LIMIT = int(os.getenv("API_RATE_LIMIT", "5"))
RATE_WINDOW = 60
RATE_TRACK_MAX_TOKENS = max(100, int(os.getenv("API_RATE_TRACK_MAX_IPS", "10000")))

# /request-access takes no login. A personal Gmail account sends 500 mails a day, and approvals and alerts use the same one.
ACCESS_MAILS_PER_ADDRESS = 5  # in 24 hours
ACCESS_MAILS_PER_MINUTE = 10
ACCESS_MAILS_PER_DAY = 200


def new_rate_log_cache(*, maxsize: int | None = None, ttl: int | None = None) -> TTLCache[int, list[float]]:
    cache_maxsize = maxsize if maxsize is not None else RATE_TRACK_MAX_TOKENS
    cache_ttl = ttl if ttl is not None else RATE_WINDOW
    return TTLCache(maxsize=max(1, cache_maxsize), ttl=max(1, cache_ttl), timer=time.time)


request_times_by_token: TTLCache[int, list[float]] = new_rate_log_cache()
rate_lock = Lock()
access_mails: list[tuple[float, str]] = []


def check_rate_limit(token_id: int) -> None:
    now = time.time()
    with rate_lock:
        timestamps = [t for t in request_times_by_token.get(token_id, []) if now - t < RATE_WINDOW]
        if len(timestamps) >= RATE_LIMIT:
            request_times_by_token[token_id] = timestamps
            raise HTTPException(status_code=429, detail="请求过于频繁，请稍后重试")
        timestamps.append(now)
        request_times_by_token[token_id] = timestamps


def check_access_mail_limit(email: str) -> None:
    now, address = time.time(), email.lower()
    with rate_lock:
        access_mails[:] = [mail for mail in access_mails if now - mail[0] < 86400]
        if (len(access_mails) >= ACCESS_MAILS_PER_DAY
                or sum(now - sent_at < RATE_WINDOW for sent_at, _ in access_mails) >= ACCESS_MAILS_PER_MINUTE
                or sum(sent_to == address for _, sent_to in access_mails) >= ACCESS_MAILS_PER_ADDRESS):
            raise HTTPException(status_code=429, detail="请求过于频繁，请稍后重试")
        access_mails.append((now, address))
