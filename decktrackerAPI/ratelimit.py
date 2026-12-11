"""
Per-app-token rate limiting for the read API.

Sliding window kept in process memory, keyed by app token id. The API runs as a
single uvicorn process, so this is exact; with several workers/replicas each would
enforce the limit on its own (effective limit = N x), which is acceptable for
server-to-server read traffic. Configure with RATE_LIMIT_PER_MINUTE (default 60;
0 disables).
"""
import time
from collections import defaultdict, deque

from fastapi import Depends, HTTPException, Response

from decktrackerAPI.auth import AppTokenRecord, get_current_token, require_scope
from decktrackerAPI.config import settings

WINDOW_SECONDS = 60.0

_hits: dict[int, deque] = defaultdict(deque)


def reset() -> None:
    _hits.clear()


def read_access(scope: str = "rank:read"):
    """Dependency: valid app token with `scope`, within its rate limit."""

    async def _dep(response: Response, token: AppTokenRecord = Depends(require_scope(scope))) -> AppTokenRecord:
        limit = settings.rate_limit_per_minute
        if limit <= 0:
            return token
        now = time.monotonic()
        hits = _hits[token.id]
        while hits and now - hits[0] >= WINDOW_SECONDS:
            hits.popleft()
        if len(hits) >= limit:
            retry_after = max(1, int(WINDOW_SECONDS - (now - hits[0])) + 1)
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded",
                headers={"Retry-After": str(retry_after)},
            )
        hits.append(now)
        response.headers["X-RateLimit-Limit"] = str(limit)
        response.headers["X-RateLimit-Remaining"] = str(limit - len(hits))
        return token

    return _dep


# ---- Collection uploads: minimum interval between two PUTs from one upload token ----------------

_last_collection_put: dict[int, float] = {}


def reset_collection_limit() -> None:
    _last_collection_put.clear()


async def collection_upload_interval(token=Depends(get_current_token)):
    """Dependency for PUT /API/collection: at most one upload per COLLECTION_MIN_INTERVAL_SECONDS
    per token (0 disables). Auth runs first, so unauthenticated calls get 401, never 429."""
    interval = settings.collection_min_interval_seconds
    if interval <= 0:
        return token
    now = time.monotonic()
    last = _last_collection_put.get(token.id)
    if last is not None and now - last < interval:
        retry_after = max(1, int(interval - (now - last)) + 1)
        raise HTTPException(
            status_code=429,
            detail="Collection uploads are limited; retry later",
            headers={"Retry-After": str(retry_after)},
        )
    _last_collection_put[token.id] = now
    return token
