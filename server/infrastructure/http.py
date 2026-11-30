"""Loop-scoped HTTP connection reuse, adapted from upstream v2.0.1.

See licenses/MHTI-upstream/. Authentication stays on individual requests;
proxy/timeout changes select another client and never inherit request headers.
"""

import asyncio
import http.cookiejar
import logging
from collections import OrderedDict
from contextlib import asynccontextmanager
from weakref import WeakKeyDictionary

import httpx

logger = logging.getLogger(__name__)
MAX_POOLED_CLIENTS = 16
_pools: WeakKeyDictionary = WeakKeyDictionary()
_retired: WeakKeyDictionary = WeakKeyDictionary()
_locks: WeakKeyDictionary = WeakKeyDictionary()


class _PoolEntry:
    __slots__ = ("context", "client", "in_use", "evicted", "closed")

    def __init__(self, context: httpx.AsyncClient, client: httpx.AsyncClient) -> None:
        self.context = context
        self.client = client
        self.in_use = 0
        self.evicted = False
        self.closed = False


def _create_stateless_cookie_jar() -> http.cookiejar.CookieJar:
    """Prevent shared clients from storing or leaking cookies across requests."""
    return http.cookiejar.CookieJar(
        policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[])
    )


async def _close_entry(entry: _PoolEntry) -> None:
    if entry.closed:
        return
    entry.closed = True
    try:
        await entry.context.__aexit__(None, None, None)
    except Exception:
        # Keys contain proxy credentials; never write them to logs.
        logger.exception("关闭共享 HTTP 客户端失败")


@asynccontextmanager
async def shared_http_client(*, proxy: str | None = None, timeout: float = 30.0):
    loop = asyncio.get_running_loop()
    lock = _locks.setdefault(loop, asyncio.Lock())
    key = (proxy or "", float(timeout))
    to_close: list[_PoolEntry] = []
    async with lock:
        pool: OrderedDict[tuple[str, float], _PoolEntry] = _pools.setdefault(
            loop, OrderedDict()
        )
        retired: set[_PoolEntry] = _retired.setdefault(loop, set())
        entry = pool.get(key)
        if entry is not None and entry.context.is_closed is not True and not entry.closed:
            pool.move_to_end(key)
            entry.in_use += 1
        else:
            if entry is not None:
                pool.pop(key, None)
            context = httpx.AsyncClient(
                proxy=proxy,
                timeout=timeout,
                cookies=_create_stateless_cookie_jar(),
            )
            client = await context.__aenter__()
            entry = _PoolEntry(context, client)
            entry.in_use = 1
            pool[key] = entry
            while len(pool) > MAX_POOLED_CLIENTS:
                _evicted_key, evicted_entry = pool.popitem(last=False)
                evicted_entry.evicted = True
                if evicted_entry.in_use == 0:
                    to_close.append(evicted_entry)
                else:
                    retired.add(evicted_entry)
    for evicted_entry in to_close:
        await _close_entry(evicted_entry)
    try:
        yield entry.client
    finally:
        close_after = False
        async with lock:
            entry.in_use = max(0, entry.in_use - 1)
            if entry.evicted and entry.in_use == 0 and not entry.closed:
                retired_set = _retired.get(loop)
                if retired_set is not None:
                    retired_set.discard(entry)
                close_after = True
        if close_after:
            await _close_entry(entry)


async def close_http_clients() -> None:
    loop = asyncio.get_running_loop()
    async with _locks.setdefault(loop, asyncio.Lock()):
        pool = _pools.pop(loop, OrderedDict())
        retired = _retired.pop(loop, set())
        entries = list(pool.values()) + list(retired)
        for entry in entries:
            entry.evicted = True
    for entry in entries:
        await _close_entry(entry)
